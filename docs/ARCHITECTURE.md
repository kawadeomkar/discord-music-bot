# Architecture

_Last full audit: 2026-07-14, verified line-by-line against `src/` on branch `task/help-command-2`._

_Durable-tier update: 2026-08-02 — history, Redis eviction, deployment topology, modules and shutdown were re-verified against `src/`. The Postgres archive is **opt-in** (`HISTORY_ARCHIVE_ENABLED`, default off) and is **not** on the `-history` read path; see [History read path](#history-read-path) and [History archive tier](#history-archive-tier)._

## Table of Contents

1. [System Overview](#system-overview)
2. [Technology Stack](#technology-stack)
3. [Deployment](#deployment)
4. [Module Reference](#module-reference)
5. [Commands Reference](#commands-reference)
6. [Configuration](#configuration)
7. [System Flows](#system-flows)
   - [Startup and Initialization](#startup-and-initialization)
   - [Voice Channel Join](#voice-channel-join)
   - [-play Command Pipeline](#-play-command-pipeline)
   - [-play --now Interjection](#-play---now-interjection)
   - [-replay](#-replay)
   - [-restart](#-restart)
   - [Source Resolution](#source-resolution)
   - [The music search fallback](#the-music-search-fallback)
     - [An age-restricted top hit](#an-age-restricted-top-hit)
     - [Reading music search](#reading-music-search)
     - [The relevance gate](#the-relevance-gate)
   - [yt-dlp Pipeline](#yt-dlp-pipeline)
   - [Playback Loop](#playback-loop)
   - [Queue Operations](#queue-operations)
   - [Now Playing Host Model](#now-playing-host-model)
   - [Queue rows](#queue-rows)
   - [Queue progress card](#queue-progress-card)
   - [Pause / Resume](#pause--resume)
   - [Auto-Disconnect](#auto-disconnect)
   - [Crash Recovery](#crash-recovery)
     - [The parked song](#the-parked-song)
   - [Graceful Shutdown](#graceful-shutdown)
8. [Data Model](#data-model)
9. [Concurrency Model](#concurrency-model)
10. [Spotify Integration](#spotify-integration)
11. [Observability](#observability)
12. [Audio Pipeline](#audio-pipeline)
13. [Per-Guild State Machine](#per-guild-state-machine)
14. [History Archive Tier](#history-archive-tier)
    - [History read path](#history-read-path)
    - [Redis memory bounds](#redis-memory-bounds)
    - [Postgres credential handling](#postgres-credential-handling)
    - [History backfill](#history-backfill)
15. [Subsystem Invariants](#subsystem-invariants)
    - [Redis connection pool](#redis-connection-pool)
    - [Redis connection retry](#redis-connection-retry)
    - [yt-dlp client strategy](#yt-dlp-client-strategy)
    - [Spotify playlist paging](#spotify-playlist-paging)
    - [Progress out of a yt-dlp worker](#progress-out-of-a-yt-dlp-worker)
    - [Stream-retry ladder](#stream-retry-ladder)
    - [yt-dlp process boundary](#yt-dlp-process-boundary)
    - [Stream probe session](#stream-probe-session)
    - [Fetch-host policy](#fetch-host-policy)
    - [Voice teardown](#voice-teardown)
    - [Queue invariant](#queue-invariant)
    - [One queue item](#one-queue-item)
    - [The ask a playing song holds](#the-ask-a-playing-song-holds)
    - [Now Playing host invariants](#now-playing-host-invariants)
    - [Debug footer seams](#debug-footer-seams)
    - [Analytics rendering](#analytics-rendering)
    - [Settings resolution](#settings-resolution)
16. [Design Decisions](#design-decisions)

---

## System Overview

The discord-music-bot is a single-process Python asyncio application. It connects to Discord's gateway, resolves audio metadata from YouTube, Spotify, or SoundCloud, and streams Opus-encoded audio to Discord voice channels via FFmpeg.

The data layer is two-tier: **Redis** holds runtime state (queue, playback state, volume — so the bot can recover after a container restart and rejoin the voice channel it was in), evictable caches, the capped `guild:{id}:history` display window, and the `history:outbox` write-ahead buffer; **Postgres** is the **opt-in** durable tier (`HISTORY_ARCHIVE_ENABLED`, default off) — the `play_history` table holds every played song, fed asynchronously from the outbox so the playback loop never awaits Postgres. The rule: data a user would miss a week later goes to Postgres; data that only matters to the running player stays in Redis, permanently. An **opt-in** OpenTelemetry pipeline (`OBSERVABILITY_ENABLED`, default off) exports traces and structured logs to a local Grafana LGTM stack — see [The observability profile](#the-observability-profile).

```mermaid
graph TD
    User["Discord User"]
    GW["Discord Gateway (WebSocket)"]
    VC["Discord Voice (UDP/Opus)"]
    Bot["discord-music-bot\n(Python 3.14 asyncio)"]
    Redis["Redis 7\n(state + cache + outbox)"]
    PG["Postgres 18\n(play_history — durable tier)"]
    LGTM["grafana/otel-lgtm\n(traces + logs + metrics)"]
    YT["YouTube CDN\n(signed stream URLs)"]
    SP["Spotify API\n(track/playlist metadata)"]
    SC["SoundCloud\n(via yt-dlp)"]

    User -->|text command| GW
    GW -->|gateway events| Bot
    Bot -->|Opus audio| VC
    VC -->|heard by| User
    Bot <-->|queue / state / cache / outbox| Redis
    Bot -->|"outbox drain (asyncpg)"| PG
    Bot -->|OTLP gRPC| LGTM
    Bot -->|yt-dlp HTTP| YT
    Bot -->|REST API| SP
    Bot -->|yt-dlp HTTP| SC
```

---

## Technology Stack

| Component | Package / Version | Role |
|---|---|---|
| Runtime | Python 3.14 (`requires-python >=3.14,<4.0`) | Asyncio event loop |
| Discord client | `discord.py` 2.7.1 | Gateway, voice, commands framework |
| Audio extraction | `yt-dlp` 2026.11.23 (exact pin; `[default, deno]` extras) | YouTube / SoundCloud metadata and stream URLs; extras ship `yt-dlp-ejs` (JS challenge solver) + the Deno runtime so yt-dlp's `web_embedded` fallback stays available |
| PO token provider | `bgutil-ytdlp-pot-provider` 2.0.2 (pip plugin, pinned to the sidecar image tag; `just pins` asserts the pair) | Mints GVS Proof-of-Origin tokens via the `discord-pot-provider` sidecar so the fallback client's formats are served at all |
| Codec | FFmpeg (system, installed in the runtime image) | Remux Opus straight through (`-c:a copy`) when the serve already is 20 ms mono or stereo Opus and volume is 1.0; decode + re-encode to Opus otherwise |
| State / cache | `redis` 8.x (`redis.asyncio` client; constraint `>=5.0.0`) | Runtime queue/state, yt-dlp URL cache, Spotify cache, `history:outbox` buffer |
| Durable tier | `asyncpg` (Postgres 18) | `play_history` archive: outbox drain writes, `-leaderboard` reads, in-app SQL migration runner (`src/db_migrate.py`) |
| Serialization | stdlib `json`, written through `src/wire.py` | Compact UTF-8 JSON for Redis payloads, byte-stable so a queue entry LREMs by value |
| HTTP client | `aiohttp` | Spotify REST API calls |
| Voice crypto | `PyNaCl` 1.6.2 | Opus packet encryption required by Discord |
| Tracing | OpenTelemetry SDK ≥1.27 + OTLP gRPC exporter | Spans for commands, playback, yt-dlp, Spotify |
| Auto-instrumentation | `opentelemetry-instrumentation-redis` / `-aiohttp-client` / `-asyncpg` | Client spans for Redis, Spotify HTTP, and Postgres calls |
| Logging | `structlog` (JSON) → OTLP log exporter | Structured logs correlated with traces |
| Type checking | `pyright` (`pythonVersion 3.14`) | Static analysis (`python -m pyright src/`, 0-error convention) |
| Testing | `pytest` + `pytest-asyncio` + `fakeredis`; `testcontainers[postgres]` for the opt-in pg tier (`RUN_PG_TESTS=1 poetry run pytest -m pg --no-cov`) | Async test suite (coverage floor 80%); real-Postgres integration tests |

---

## Deployment

These containers are defined in [docker-compose.yml](../docker-compose.yml). A default deployment runs three — the bot, Redis and the PO-token sidecar; Postgres and the observability stack are on opt-in compose profiles:

| Container | Image | Key config |
|---|---|---|
| `discord-music-bot` | Local build (tagged with git SHA) | `restart: always`, `network_mode: host`, `depends_on: service_healthy` on Redis, named volume for yt-dlp's disk cache (player JS + solved challenges survive restarts) |
| `discord-redis` | `redis:7-alpine` | AOF persistence, 256 MB `volatile-lru` eviction, healthcheck |
| `discord-postgres` | `postgres:18-alpine` | The durable tier (`play_history`). On the `archive` profile, which the deploy tooling activates from `HISTORY_ARCHIVE_ENABLED` — Compose never reads that flag itself, so a raw `docker compose up` deploys no Postgres; NOT in `depends_on` — the outbox buffers in Redis until it comes up. Volume target is `/var/lib/postgresql` (the 18+ image layout — the old `.../data` path would store the cluster outside the volume) plus a `postgres-backups` volume at `/backups` for `pg_backup.sh`'s nightly dumps |
| `discord-pot-provider` | `brainicism/bgutil-ytdlp-pot-provider:2.0.2` (tag locked to the pip plugin pin) | GVS Proof-of-Origin token minting for yt-dlp's fallback client, `127.0.0.1:4416`; NOT in `depends_on` — the bot degrades gracefully without it (see [PO_TOKEN_SIDECAR_PLAN.md](PO_TOKEN_SIDECAR_PLAN.md)) |
| `discord-otel-lgtm` | `grafana/otel-lgtm` | All-in-one Grafana (UI `:3000`) + Tempo + Loki + Prometheus, OTLP gRPC on `:4317`. On the `observability` profile, which the deploy tooling activates from `OBSERVABILITY_ENABLED` ([The observability profile](#the-observability-profile)) |

`network_mode: host` is used because the bot makes only outbound connections — no inbound ports are needed.

Redis is configured with:
- `appendonly yes` + `appendfsync everysec` — data survives container restarts with at most 1 second of loss
- `maxmemory 256mb` + `maxmemory-policy volatile-lru` — **only TTL-carrying keys are eviction candidates**. Caches (`ytdl:*`, `spotify:*`) and the `guild:{id}:{state,queue,now_playing}` keys carry TTLs and are reconstructible or re-creatable. **Four kinds of key deliberately carry none** and must never become candidates: `history:outbox` (plays not yet durable in Postgres), `guild:{id}:history` (the capped, PERSISTed window `-history` reads), `guild:{id}:config` (a guild's durable choices — evicting one silently reverts a setting the guild made) and `bot:{application_id}:config` (the operator's bot-wide overrides). Never switch to `allkeys-*` — see [Redis memory bounds](#redis-memory-bounds)

```mermaid
graph LR
    subgraph Host["Host (network_mode: host)"]
        subgraph compose["docker-compose"]
            Bot["discord-music-bot\n(Python 3.14)"]
            Redis["discord-redis\n(Redis 7-alpine)\n127.0.0.1:6379"]
            PG["discord-postgres\n(Postgres 18-alpine)\n127.0.0.1:5432"]
            POT["discord-pot-provider\n(bgutil)\n127.0.0.1:4416"]
            LGTM["discord-otel-lgtm (opt-in)\nGrafana :3000\nOTLP gRPC :4317"]
        end
        Bot -->|"localhost:6379"| Redis
        Bot -->|"localhost:5432 (asyncpg)"| PG
        Bot -->|"localhost:4416 (PO tokens)"| POT
        Bot -->|"localhost:4317"| LGTM
    end
    Bot -->|"HTTPS / WSS"| Internet["Discord / YouTube / Spotify"]
```

**Dockerfile** ([Dockerfile](../Dockerfile)) — multi-stage on `python:3.14-slim`:

| Stage | Contents |
|---|---|
| `base` | Env defaults; Poetry 2.1.3 pinned via `POETRY_VERSION`; in-project venvs |
| `builder` | `build-essential`, Poetry, `poetry install --only=main` with BuildKit cache mounts (pip + poetry caches persist across builds — matters for yt-dlp's frequent updates and pynacl's C compile) |
| `test` | Builder venv + `--only=main,test` deps + `tests/`; used by the container-test CI job, never pushed |
| `runtime` | `ffmpeg` via apt, venv copied from builder (no Poetry in the final image), `src/` copied last for layer caching, `CMD python -m src.main`, `ENVIRONMENT=production` build-arg default |

**Build & deploy**: three pipelines share one image (the `Dockerfile` runtime stage), one test gate (`just check` — ruff, pyright, pytest), and one secret set — they diverge only at the "run it" step. (1) **Compose** — [build_docker.sh](../build_docker.sh): gate, build the image tagged `:latest` + `:$GIT_SHA`, then hand off to [deploy_docker.sh](../deploy_docker.sh), which resolves the `archive` and `observability` profiles from `HISTORY_ARCHIVE_ENABLED` and `OBSERVABILITY_ENABLED`, applies pending migrations through the `db-migrate` one-shot (gating the deploy on the result, so a failed migration leaves the running bot untouched), and then `docker compose up -d`. Build and deploy are separate entry points on purpose (build once, deploy many): `./deploy_docker.sh <git-sha>` rolls back to any already-built image without a rebuild or a re-run of the gate, and refuses tags absent from the local store rather than letting Compose build one from the working tree and label it with that SHA. Developer-facing verbs (`just lint|types|test|check|build|up`) are indexed in the [justfile](../justfile), which CI's lint and test jobs also call rather than reimplement. (2) **Kubernetes dev** — `build_k8s_dev.sh`: same local gate, then an atomic Kustomize apply to Docker Desktop's built-in cluster (shared image store, no registry). (3) **Kubernetes prod** — `build_k8s_prod.sh`: deploy-only and provenance-gated (HEAD on `origin/main`, CI-built GHCR image must exist) against the k3s server. The two k8s entry points share their cluster guards and the atomic apply via `k8s_common.sh`; the compose and dev-cluster paths share the test gate and image build via [build_common.sh](../build_common.sh) — both are sourced libraries, not runnable. Teardown (either cluster): `k8s_down.sh`, the `docker compose down` peer. Manifests: `deploy/k8s/` (base + dev/production overlays); ops: `deploy/k8s/README.md`. Deploys are seamless by design — the pod is killed without cleanup and the next boot's crash recovery resumes playback (never "fix" the missing SIGTERM handler). At most one pipeline runs the bot at a time (single Discord token). CI (`.github/workflows/`) runs lint/type/test **and** the GHCR image build in one workflow (`ci.yml` — the build job is `needs`-gated on the three check jobs and `if`-gated to pushes on `main`; it was split out into a `build.yml` triggered by `workflow_run` until that turned out to tag images with the default branch's tip rather than the commit that passed), plus security scans (`security.yml`). Python setup is shared by `.github/actions/setup-python-env`.

> **Note (2026-07-21):** the two Kubernetes pipelines and `k8s_common.sh` / `k8s_down.sh` above are written and dev-validated but **unmerged** (`task/k8s-deployment*`); only the Compose pipeline exists on `main` today. `build_common.sh` on `main` already exposes the exact API those branches source (`resolve_environment` / `run_test_gate` / `build_runtime_image`) so the merge stays a one-file resolution.

---

## Module Reference

```mermaid
graph TD
    main["src/main.py\nMusicBotApp + MusicContext"]
    musicbot["src/musicbot.py\nMusicBot (Cog)"]
    musicplayer["src/musicplayer.py\nMusicPlayer"]
    guild_queue["src/guild_queue.py\nGuildQueue"]
    guild_history["src/guild_history.py\nGuildHistory"]
    guild_state["src/guild_state.py\nschema / value objects"]
    history_archive["src/history_archive.py\nPostgresHistoryArchive + drainer"]
    db["src/db_migrate.py\nSQL migration runner"]
    queue_item["src/queue_item.py\nQueueObject"]
    youtube["src/youtube.py\nYTDL"]
    ytdlp_pool["src/ytdlp_pool.py\nYtdlpPool"]
    sources["src/sources.py\nparse_input + source types"]
    spotify["src/spotify.py\nSpotify client"]
    redis_client["src/redis_client.py\nGuildRedisStore + cache helpers"]
    telemetry["src/telemetry.py\nOTel + structlog setup"]
    config["src/config.py\nENVIRONMENT + tunables"]
    settings_mod["src/settings.py\n-settings registry + grammar"]
    settings_cmd["src/commands/settings.py\n-settings body"]
    settings_card["src/settings_card.py\n-settings embeds"]
    help_cmd["src/help.py\nMusicHelpCommand"]
    dashboard["src/dashboard.py\noptimistic-send + live-edit driver"]
    ping["src/ping.py\n-ping probes + rendering"]
    debug_mod["src/debug.py\n-debug snapshot + debug mode"]
    analytics_card["src/analytics_card.py\n-analytics flags + cache + embed"]
    analytics_render["src/analytics_render.py\nsix-panel figure"]
    chart_pool["src/chart_pool.py\nchart render pool"]
    util["src/util.py\nlogging + embed helpers"]

    main --> musicbot
    main --> redis_client
    main --> telemetry
    main --> config
    main --> help_cmd
    main --> db
    main --> history_archive
    musicbot --> musicplayer
    musicbot --> ping
    musicbot --> debug_mod
    ping --> dashboard
    debug_mod --> dashboard
    debug_mod --> ping
    main --> debug_mod
    musicbot --> sources
    musicbot --> spotify
    musicbot --> youtube
    musicplayer --> guild_queue
    guild_queue --> queue_item
    youtube --> queue_item
    musicplayer --> guild_history
    musicplayer --> youtube
    musicplayer --> redis_client
    guild_queue --> guild_state
    guild_queue --> redis_client
    guild_history --> redis_client
    guild_history --> history_archive
    history_archive --> db
    history_archive --> guild_state
    history_archive --> redis_client
    redis_client --> guild_state
    youtube --> redis_client
    youtube --> ytdlp_pool
    musicbot --> analytics_card
    musicbot --> analytics_render
    musicbot --> chart_pool
    analytics_card --> guild_state
    analytics_render --> guild_state
    chart_pool --> ytdlp_pool
    main --> chart_pool
    spotify --> redis_client
    settings_mod --> config
    settings_mod --> guild_state
    musicbot --> settings_cmd
    settings_cmd --> settings_mod
    settings_cmd --> settings_card
    settings_card --> settings_mod
```

| Module | Responsibility |
|---|---|
| `main.py` | Entry point. `MusicBotApp` (extends `AutoShardedBot`): `setup_hook` creates the Redis pool, wires the durable tier when **`HISTORY_ARCHIVE_ENABLED` is true** (`PostgresHistoryArchive` → `HistoryOutboxDrainer.start()`) — the flag is the consent gate, never URL presence: enabled without `POSTGRES_URL` **raises**, and disabled ignores a set one with an INFO, leaving bit-identical pre-Postgres behavior, and loads extensions; `close()` tears down drainer → database → Redis pool and flushes telemetry off-loop; `invoke()` is overridden so that `--help` anywhere in a command message short-circuits to that command's help embed *before* any check or argument parsing runs; `help_command=MusicHelpCommand()` replaces discord.py's plaintext default. `MusicContext` (custom `commands.Context`, installed via `get_context` override): its `send()` glues the Now Playing embed block to the bottom of the player's channel (see [Now Playing Host Model](#now-playing-host-model)). `main()` calls `setup_telemetry()` before anything else. |
| `musicbot.py` | `MusicBot` Cog. All Discord commands (including `-play --now`, which resolves a source and calls `MusicPlayer.interject()`). Owns `mps: dict[guild_id → MusicPlayer]`, `debug_settings`, `guild_settings` (the settings cache and only writer of `guild:{id}:config`), and per-command OTel spans + structlog contextvars (`cog_before_invoke`/`cog_after_invoke`). Handles voice-state events (auto-disconnect), crash recovery via `on_ready` (`_recover_after_ready`: the settings hydrate pass, then one restore per guild), and `on_guild_join`/`on_guild_remove` (hydrate / `GuildSettings.forget`). |
| `musicplayer.py` | Per-guild playback orchestration: `loop()` task, prefetch task, progress-bar task, Now-Playing host management, embeds/ETA, presence updates, pause/resume accounting, `--now` interjection (`interject()` → `InterjectOutcome`, resume-entry bookkeeping via `_skip_history_for`), and the public hooks `-restart` drives from `commands/restart.py` (`still_live()`, `stop_if_live()`, `unpark_live()`, `ensure_prefetch()`, `hand_over_to_restart()`) and `stop_live()`, the stop `-skip` and `-jump` issue. Delegates every queue operation to `self.queue: GuildQueue` and history to `self.history: GuildHistory`. |
| `guild_queue.py` | `GuildQueue` — the queue domain class. Privately owns **one deque plus a cursor into it** (`_items[:_cursor]` claimed, `_items[_cursor:]` pending) and the Redis mirror, along with the bulk-mutation mutex, the generation counter, and the `_wake` Event whose sole writer is `_sync_wake()`. Every queue operation (put/clear/shuffle/remove/restore/dequeue bookkeeping) lives here. This replaced an `asyncio.Queue` plus a parallel display `deque` whose agreement had to be maintained by hand — see [Queue invariant](#queue-invariant). |
| `guild_history.py` | `GuildHistory` — played-song history domain class. Two legs, both bounded at `HISTORY_CACHE_LIMIT` (50): the PERSISTed `guild:{id}:history` Redis list and an in-memory deque of the same window. `recent()` merges those two and **never reads Postgres** — see [History read path](#history-read-path). Writes additionally XADD the outbox while the archive is enabled. |
| `guild_state.py` | Schema module: **every byte persisted to Redis is defined here**. Field-name constants (`StateField`, `NowPlayingField`, `QueueEntryField`, `ConfigField`, with `ConfigFieldName` as its `Literal` type) + frozen value objects (`GuildStateData`, `NowPlayingData`, `SongQueueEntry`, `GuildPlaybackSnapshot`, `HistoryEntry`, `GuildConfig`) with `from_redis`/`to_redis` converters. `GuildConfig` is the durable-settings object behind `guild:{id}:config`, and every one of its fields is `Optional` on purpose: absent means "follow the host default", which an explicit `False`/`0.0` does not. `CONFIG_DOMAIN` maps each numeric config field to a `ConfigDomain` (`lo`, `hi`, and whether `OFF_SECS` means off), and `GuildConfig.__post_init__` reads a value outside it as unset, with a WARNING, wherever a `GuildConfig` is built; the legacy `:state` volume parses through the same domain. `CONFIG_WRITER_FIELD` (`writer_app_id`) is a wire field beside the settings, not one of them: the application that last wrote the hash. `parse_number_fields` reads `bot:{application_id}:config`: the caller names the float and the count fields (`BotConfigStore` takes them from `config.KNOBS`, which this module cannot import), it only parses (a count is an exact `int()`), and the bounds stay with the `-settings` registry. `DEFAULT_IDLE_TIMEOUT_SECS`/`DEFAULT_ALONE_TIMEOUT_SECS` sit here, because the `-settings` registry, the playback loop and the watchdog all read them and this is the one module that imports nothing from `src`. Pure data — no domain logic, no project runtime imports. Wire formats are pinned by golden-fixture tests. |
| `wire.py` | `dumps()`, the one JSON encoder for everything written to Redis or hashed: compact separators, raw UTF-8, `allow_nan=False`, optional `sort_keys` (the `-analytics` digest). Queue entries are LREMed by value, so its bytes must not drift between builds; `tests/test_wire.py` pins them and fails if orjson becomes importable, since discord.py then switches to it. Reads call `json.loads` directly. Stdlib only, so `guild_state`, which chart workers import, stays light. |
| `db_migrate.py` | The SQL migration runner (`python -m src.db_migrate`, also `just db-migrate`). Forward-only `NNNN_description.sql` files in `migrations/`, ordered numerically, recorded in the `schema_migrations` ledger, each applied in its own transaction under `pg_advisory_xact_lock` (so a migration must be idempotent-safe on retry). Holds `EXPECTED_SCHEMA_VERSION`; the app verifies that version and never applies DDL itself. Every deploy runs it before recreating the bot and aborts on failure; a database ahead of the build exits 0 with a note, matching the archive's own tolerance, so rollbacks deploy. `POSTGRES_MIGRATE_URL` lets migrations run as a higher-privilege role. |
| `history_archive.py` | Postgres archive + drainer: `HistoryArchive` protocol (writes), `ArchiveReader` protocol (the read surface MusicBot holds: `-ping`'s liveness probe and `-leaderboard`'s aggregate), `PostgresHistoryArchive` (lazy asyncpg pool, `HistoryEntry`↔row mapping, schema-version check, `leaderboard()`), `HistoryOutboxDrainer` (one supervised task per process: replay this consumer's pending IDs → read new → `INSERT … ON CONFLICT DO NOTHING` → `XACK`+`XDEL` by ID; at-least-once, deduped by `play_history_dedup`). The outbox is a **stream with a `drainers` consumer group**, so two live drainers are safe by construction. Present only when `HISTORY_ARCHIVE_ENABLED` is true. |
| `backfill_history.py` | One-shot CLI (`just db-backfill [--dry-run]`): copies pre-archive `guild:{id}:history` entries into `play_history`, stamping the real guild id from the key (legacy entries parse as `guild_id=0`). Inserts directly rather than through the outbox. Idempotent (dedup index + ON CONFLICT), so it is safe to re-run and safe to interrupt. Must run **before** this build is deployed — `push_history` LTRIMs each list on the guild's next song end. |
| `queue_item.py` | The live queue item: `QueueObject`, one type for a resolved song and a search still to resolve ([one queue item](#one-queue-item)), the ask-time analytics it carries as two fields, and `NpCard`, the card a resume tail disposes of, with `NpHostRef` as its runtime half. Pure data with no project imports; `GuildQueue` owns the items and `guild_state.py` their bytes at rest. |
| `youtube.py` | yt-dlp integration. `YTDL(FFmpegOpusAudio)` with frame-counted position tracking. `yt_source`, `yt_stream`, `prefetch_stream`, `yt_playlist` classmethods. Holds the process's one `YtdlpPool` instance. |
| `ytdlp_pool.py` | `YtdlpPool` — lifecycle for the process pool that runs yt-dlp extraction: lazy creation, prewarm, heal-a-broken-pool-once, bounded shutdown, `PoolClosedError` after close. Knows nothing about yt-dlp (the callable is supplied per call). |
| `hostguard.py` | Which addresses the bot may connect to: `is_public_address`, the extraction workers' `socket.getaddrinfo` guard (`install_resolver_guard`), the probe session's `GuardedConnector`, and `refused_by_guard`, which finds a refusal inside the errors the HTTP stacks wrap it in. See [Fetch-host policy](#fetch-host-policy). |
| `sources.py` | Input parsing. `parse_input`/`parse_url` classify a string into `YTSource` (track or playlist), `SpotifySource` (track, playlist or album), or `SoundcloudSource`; a Spotify link of any other type, or with no id, raises `UnsupportedSpotifyLinkError`. `is_link` is the one link-or-text verdict every other caller asks. |
| `spotify.py` | Spotify Client Credentials API over aiohttp. Double-checked locking for token refresh; token itself is Redis-cached across restarts. `track`, `playlist`, `album` methods with per-type Redis cache TTLs. |
| `redis_client.py` | Connection-pool lifecycle + `GuildRedisStore` (per-guild Redis ops: queue/state/now-playing/history/config keys, pause epochs, recovery gate + lock, atomic start-song transaction). Every write to `guild:{id}:config` `PERSIST`s it and no path `EXPIRE`s it — that key is a guild's durable settings and is excluded from every shared TTL pipeline. Its config methods: `read_config` (None when the read failed, so it stays apart from a guild that never chose), the dedicated `set_volume`/`migrate_volume` (both refuse a volume outside `CONFIG_DOMAIN`), `set_debug_mode`, the generic `update_config` (refuses those two fields and an empty config), `reset_config_fields` and `reset_volume` (both copies, one MULTI); each setter stamps `writer_app_id` when passed `writer=` and deletes `RETIRED_CONFIG_FIELDS`. Every config reader, `get_playback_snapshot` and the batch readers included, reads a key that is not a hash as unset rather than as a failed read: no later read can change it, so a failure would be retried, and reported unreadable, for good. `BotConfigStore` is the same shape for `bot:{application_id}:config` — `read_config`, `update_config`, `reset_config_fields` — on `@_bot_op`, `_guild_op`'s sibling. Module-level `cache_get`/`cache_set`, the outbox-stream helpers, `iter_guild_configs` (pipelined, chunked, one dict per batch, which `GuildSettings.hydrate` merges before reading the next — the per-guild fan-out it replaced exhausted the connection pool above `max_connections` guilds and reported the failures as "never chose"; one guild's error reply omits that guild alone, with one WARNING per batch rather than per guild), `read_config_writers` (the stamps, on the same contract), `scan_guild_config_ids` (a bounded `SCAN`, None on any failure) and Spotify-token helpers. Every store method catches and logs Redis errors — Redis being down degrades persistence, never playback. |
| `leaderboard.py` | `-leaderboard`'s tunables (`TOP_N`, `MAX_DAYS`, `CACHE_TTL_SECS`), `LeaderboardFlags`, the Redis result-cache codec (`cache_key`/`to_cache`/`from_cache`, versioned so a shape change cannot decode stale) and the embed renderer (`build_embed`). Pure — takes a `Leaderboard` and returns strings, dicts or an embed. The command stays on the cog, where dispatch, the archive handle and the error-embed policy are. Cannot live in `util.py`: that module is in the yt-dlp worker import graph and this one reads `history_archive`'s `Leaderboard`. Its two row types (`TopListener`, `TopSong`) are `guild_state`'s, shared with `-analytics` — the chart render worker imports that module and must not pull in asyncpg. |
| `analytics_card.py` | `-analytics`'s window allowlist (`{7, 30, 90, 365}` — see [Analytics rendering](#analytics-rendering)), `AnalyticsFlags`, both Redis cache codecs (the JSON aggregate and the PNG's aggregate-digest key), and the embed renderer. Pure, like `leaderboard.py`, and named `_card` beside `commands/analytics.py`, which holds only the command's entry point. **Every human-authored string the command shows is rendered here**, never in the image. |
| `analytics_render.py` | The six-panel figure. Imports matplotlib **inside** `build_figure`, never at module scope, and constructs nothing at module scope at all — a spawned worker re-imports it. `_ascii_safe()` raises on anything the bundled font cannot draw. Imports nothing from `src/` except `guild_state`. |
| `chart_pool.py` | The chart pool's only home: one lazily-spawned `YtdlpPool(max_workers=1, name="chart render")`, plus `chart_available()` (a `find_spec` lookup, so it never pays matplotlib's import). Exists so there IS a stable name for `main.py` to close, `debug.py` to read and `conftest.py` to patch; imports only `ytdlp_pool`. |
| `telemetry.py` | `setup_telemetry()` (tracer + logger + **meter** providers, OTLP gRPC exporters, structlog config, asyncpg/redis/aiohttp auto-instrumentation; no-op when `OTEL_SDK_DISABLED=true`), `get_tracer()`, `get_meter()` (API-level proxy — instruments created before setup are no-ops that upgrade when the provider lands), `shutdown_telemetry()` (force-flush incl. metrics). |
| `config.py` | The one module that answers "what does the bot read from the environment?". `ENVIRONMENT` (from `$ENVIRONMENT`, default `development`; `main()` may infer `production`/the branch slug from git before telemetry starts), `NOW_PLAYING_UPDATE_INTERVAL_SECS` (3.0, floor 1.0), `STREAM_PROBE_TIMEOUT_SECS` (2.0, floor 0.1), `LIVENESS_INTERVAL_SECS` (15.0, between 1 and 60), the four live-dashboard knobs `PING_TICK_SECS`/`PING_DEADLINE_SECS` (1.0/3.0) and `DEBUG_TICK_SECS`/`DEBUG_DEADLINE_SECS` (1.0/8.0), and `ANALYTICS_RENDER_DEADLINE_SECS` (20.0) — read through `_float_env`, which names each floor in a `_MIN_*` constant beside its knob and refuses non-finite values separately from that floor (and from an optional maximum) because `inf` makes a deadline never expire (the command holds its `max_concurrency` slot forever) and a tick of `0` turns the driver's timed wait into a hot spin. `YTDLP_POOL_WORKERS` (4, floor 1) and the other integer knobs go through `_int_env`. Each `-settings bot` knob is declared once, as a `Knob` handle named as its variable in lower case (`ping_tick_secs = _secs("PING_TICK_SECS", …)`): calling it returns the override, else the environment value, and it carries `env`, `field`, `kind`, `floor`, `baseline`, `override()`, `set_override()` and `clear_override()`; `KNOBS` holds them all by field ([Settings resolution](#settings-resolution)). Plus the call-time accessors: `bot_settings_overrides_ignored()` (`BOT_SETTINGS_OVERRIDES`: `apply` or `ignore`, garbage raises), `history_archive_enabled()`, `postgres_url()`, `using_default_postgres_password()`, `debug_mode_default()` (the host default for guilds that have never chosen — a stored `guild:{id}:config` choice wins over it) and `debug_prometheus_url()`. Every boolean goes through one strict parse table: unset and empty are False, a typo raises rather than silently reading as off. |
| `settings.py` | The `-settings` machinery. Pure: `SETTINGS`, one `SettingSpec` per setting chat may show or change (scope, kind, label, bounds, and the `config` knob a bot setting overrides), and the functions every surface shares — `parse_value` (each kind's grammar matched in full with `re.ASCII`, then the bounds), `format_value` (one rendering per kind, each parsing back), `in_bounds`/`check_write`, `named`/`suggest`, and `parse_settings_args`, which reads one line of chat into a `SettingsRequest` or a `Refusal` whose text never quotes the input. A server setting's bounds are its field's `CONFIG_DOMAIN`; a bot setting's chat minimum sits above the floor `config.env_floor` recorded. `config.py` reads the environment; this module decides what chat may set. `GuildSettings` (on the cog) caches every server's `guild:{id}:config` and is the only writer of it ([Settings resolution](#settings-resolution)). `BotSettings` (on `MusicBotApp`) applies the operator's stored overrides from `bot:{application_id}:config` to `config`'s accessors, holds the session-only `debug-default`, and honours `BOT_SETTINGS_OVERRIDES=ignore` ([Settings resolution](#settings-resolution)). |
| `settings_card.py` | `-settings`' embeds, pure like `analytics_card.py`: the server card (three prose lines per setting, grouped as the registry groups them: `**label** · value · source`, its one-clause summary, and the command that changes it with the range that command accepts now, `` `-settings leave-when-idle <value>` · 5:00–30:00 ``; prose because code blocks wrap badly on a phone, and a group past Discord's 1,024-character field continues in a `(cont.)` field), the operator-only bot card (the same three lines per bot setting, its command naming the key, `` `-settings bot heartbeat <value>` · 2s–30s ``, with the operator's source labels, `5s · bot owner; env 3s`), one setting's detail, and every change and refusal reply. Values render through the registry's `format_value`, so a value copied off a card parses back. The bot card is never a second embed on `-settings`: a response in the player's home channel becomes the Now Playing host, whose embeds ride every progress tick. |
| `commands/settings.py` | `-settings`' body: parse the one-line request (`parse_settings_args`, with the message tail so a line break after the command word still counts), stay silent on a refused bullet-shaped message, check who may do it, then read through `GuildSettings.load` (bounded) and write through `GuildSettings.write`/`reset`. A reply's "(was …)" is the write's own `WriteResult.previous`, never a read taken before the lock. Every send passes `AllowedMentions.none()`. |
| `help.py` | `MusicHelpCommand` — a `commands.HelpCommand` subclass rendering the command list and per-command help as man(1)-styled embeds (NAME / SYNOPSIS / DESCRIPTION / EXAMPLES / NOTES). Per-command copy (`brief`/`help`/`usage`/`extras`) lives on the command declarations in `musicbot.py`; categories/order come from `CATEGORY_COMMANDS`. `get_destination()` returns the `MusicContext` (not the bare channel) so help output routes through the NP-block attach path. |
| `dashboard.py` | `run_live_dashboard` — the optimistic-send + live-edit driver `-ping` and `-debug` share. Launch the probes concurrently, send what is already known immediately, edit that **one** message as results land, and stop at a deadline so a dead dependency cannot hold the reply open forever. Only the sequencing lives here: what a "result" *is* (a `ProbeResult` row, a block of rendered lines) stays with the caller, which supplies `settle`/`abandon`/`render` callbacks over its own state. Edits only when the render actually changed, so the common case is one edit rather than one per tick. Every probe's exception is retrieved wherever it settles — one cancelled at the deadline can still raise while unwinding, *after* the driver has returned. Both callers reply through `ctx.channel.send`, never `MusicContext.send`: a message an edit loop owns must not also be the NP host — see [Now Playing Host Model](#now-playing-host-model). |
| `ping.py` | `-ping`'s probes and rows: Discord, Redis, Spotify, the Postgres archive and the OTLP endpoint, plus the bot / yt-dlp / FFmpeg version tuple (`collect_versions`, cached and executor-hopped). Sequencing is `dashboard.py`; `musicbot.py` holds only the command registration. The probes are deliberately **not** shared with a healthz endpoint — healthz must stay a dumb liveness probe, or a Redis blip becomes a pod restart loop. |
| `debug.py` | `-debug`: the snapshot's collectors and rendering, plus `--enable`/`--disable` argument parsing. **Observation-only by rule** — nothing here changes playback, caching, queueing or persistence, which is what keeps "test with debug on, ship with debug off" a valid methodology. Every collector degrades to a labeled `unknown`/`n/a` rather than raising (`_safe_block`): a debug tool that crashes is worse than no debug tool. The host blocks are gated on bot ownership at **collection**, not at render, so a non-owner's `-debug` launches no probe at all — the public surface is versions plus this server's own player/voice state and the settings it has changed. The `Config` block renders a deny-by-default allowlist: `SECRET` variables show `set`/`unset` and never a value, `URL` variables lose userinfo, credential-bearing query params and the host itself. `musicbot.py` owns the command registration. `DebugSettings` holds each guild's debug-mode choice as a projection of `debug_mode` that `GuildSettings` writes (`apply_choices`, `drop`) — it has no writer of its own — and the operator's session `debug-default` (`set_default_override`). |
| `util.py` | `get_logger` (structlog), `queue_message` (numbered list, capped at 10), `fmt_duration`/`fmt_seconds` (the clock, and the shortest seconds text that parses back to the same float), `DASHES` (every dash a keyboard substitutes for `-`), `codeblock_fields` (lines split across 1024-char code-block fields), `notice_embed`/`send_embed` (every command response is an embed — see design note), `cancel_task`, `latency_color`, `trace_footer`, `record_span_error`, `is_operator` (the owner check `-debug` and `-ping` share: fails closed, never raises, and a lookup that raised answers False for 60s without asking again; `owner_lookup_backing_off` says when). |

**Key types:**

| Type | Module | Description |
|---|---|---|
| `QueueObject` | `queue_item.py` | Frozen, slotted, keyword-only dataclass, compared and hashed by identity (`eq=False`): `webpage_url`, `title`, `requester`, `ts` (seek secs), `user_input`, `duration`, `uploader`, `thumbnail`, `persisted` (False only for the crash-recovered current song), `search` (the `ytsearch:` term while the item is unresolved — [one queue item](#one-queue-item)) |
| `NpCard` | `queue_item.py` | Frozen, slotted, keyword-only dataclass: `message_id`, `channel_id` (from `message.channel.id`, never the home channel), `dedicated` — the authorization for the by-id delete — and a runtime-only `host_ref` (`NpHostRef`: the `Message` and its own embeds, the only thing that can strip-edit a response host). None on an item with nothing to clean up |
| `YTDL` | `youtube.py` | `FFmpegOpusAudio` subclass with full song metadata; holds the `QueueObject` it plays (`queued`) and answers the ask off it ([the ask a playing song holds](#the-ask-a-playing-song-holds)); counts its own `read()` calls → `elapsed_secs`/`position_secs`; the object passed to `voice_client.play()` |
| `YTSource` | `sources.py` | Frozen, slotted, keyword-only dataclass: `url`, `ytsearch`, `ts`, `type` (`SourceType.TRACK`/`PLAYLIST`), `index` (the playlist's 1-based start position), and `source_id`/`collection_id` — a parse result, never a queue item. The two ids are [the parse's identity](#source-identity), and `source_id` also tells whether `ts` belongs to the queued head. |
| `SpotifySource` | `sources.py` | Frozen, slotted, keyword-only dataclass: `type` (`SourceType.TRACK`/`PLAYLIST`/`ALBUM`), `id`; `url` is the canonical open.spotify.com link, and `source_id`/`collection_id` are properties over the two of them. |
| `SoundcloudSource` | `sources.py` | Frozen, slotted, keyword-only dataclass: `url`; `source_id` is a property read from its path. |
| `GuildQueue` | `guild_queue.py` | Queue domain class; every live item is a `QueueObject`, resolved or not ([one queue item](#one-queue-item)) |
| `SongQueueEntry` | `guild_state.py` | The at-rest queue entry (`"qobj"`), one shape for every item. It carries `search`, the term an unresolved item resolves through — `ytsearch` on the wire only when non-empty, so a resolved entry's bytes are unchanged — and `GuildQueue._rehydrate` restores such an item unresolved. A resolved Spotify item's `resolved_from` (the search it came from) rides flat as `resolved_term` / `resolved_isrc` / `resolved_secs`, likewise only when set. It also carries the interjection fields `interjected` / `is_resume` / `start_paused`, the play's start `played_at`, the `np_message_id` / `np_channel_id` / `np_dedicated` pointer a resume tail disposes its fragment's card by, the ask-time analytics `queued_at` / `queue_position` (the item's own two fields, flat on the wire too), the parse-time `query_source`, and `user_input` — what the user typed, which `-remove` matches on. For an unresolved Spotify-playlist track that field is the **only** surviving record of the playlist link: its `ytsearch` is a title the expansion generated, and the YouTube URL it resolves to names neither. `GuildQueue._rehydrate` makes a user of `requester_id` at restore — this guild's member, else the bot's user cache (a member who left keeps their plays), else the caller's fallback requester, else `guild.owner`, else the entry is dropped |
| `GuildStateData` / `NowPlayingData` / `GuildPlaybackSnapshot` | `guild_state.py` | Typed snapshots of the state hash, now-playing hash, and the full restore read |
| `HistoryEntry` | `guild_state.py` | One played song (title, url, durations, requester, `guild_id`, `played_at`, `message_id`, `channel_id`, `queued_at`, `queue_position`, `query_source`) — the wire format shared by the Redis display list, the outbox, and the Postgres row mapping |
| `GuildRedisStore` | `redis_client.py` | Per-guild Redis operations namespace |
| `BotConfigStore` | `redis_client.py` | Redis operations on `bot:{application_id}:config` |

---

## Commands Reference

All commands use the prefix `-`. `strip_after_prefix=True` so `-play`, `- play`, and `-  play` all work.

Every command also accepts a `--help` flag anywhere in its message: `MusicBotApp.invoke()` short-circuits to that command's help embed **before** any check, the `validate_commands` voice-channel gate, or argument parsing runs — so `-play --help` answers from outside a voice channel instead of searching YouTube for the string `"--help"`. It is equivalent to `-help <command>`.

| Command | Aliases | Arguments | Description |
|---|---|---|---|
| `-play` | `p`, `sing` | `url` | Enqueue a YouTube URL / search / **YouTube playlist**, Spotify track/album/playlist, or SoundCloud URL. Joins voice first if not connected. |
| `-play --now` | — | `url` | Interject a song **immediately**, parking the current one to resume from its exact position afterward. Behaves as a plain `-play` when nothing is live. A playlist comes in full: its head interrupts and the rest queue behind it, so the parked song returns only after the last track. See [-play --now Interjection](#-play---now-interjection). |
| `-play --next` | — | `url` | Front-insert without interrupting: the song plays when the current one ends. A playlist front-inserts in full, in order. Identical to a plain `-play` when nothing is queued, since a front insert into an empty queue *is* an append. Goes through `MusicPlayer.queue_put_next`, which neutralizes the loop's prefetch first — a bare `put_front` lands behind the prefetch's open claim and the song plays second. |
| `-skip` | `sk` | — | Stop the current song and advance to the next. |
| `-stop` | `st` | — | Stop playback, disconnect from voice, and clean up the player. |
| `-pause` | `po` | — | Pause playback. Adds ⏸️ and sends a confirmation embed showing the frozen position. |
| `-resume` | `r` | — | Resume paused playback; the paused card leaves the block, and a response hosting it is re-hosted so the bar sits at the channel bottom. |
| `-replay` | `rp`, `previous` | — | Play the last song that finished again from `0:00`, passing over the live song and songs parked to resume: built straight from the `HistoryEntry` (`commands/replay.py`'s `replay_item()`), so nothing is resolved. Interrupts a live song, which resumes after it; plays next with nothing live; joins first, then front-inserts, when out of voice. 5 s guild cooldown. See [-replay](#-replay). |
| `-restart` | `rs` | — | Restart the live song from its beginning: a copy carrying no `ts` is front-inserted (`commands/restart.py`'s `restart_current()` → `RestartOutcome`), resolved, and the song is stopped. Nothing is dropped from the queue. Refused below `MIN_RESTART_POSITION_SECS`. See [-restart](#-restart). |
| `-join` | `summon` | — | Join the user's voice channel (`connect(timeout=10.0)`). Saves channel IDs to Redis. |
| `-shuffle` | — | — | Shuffle all songs currently in the queue (requires 4+ songs). |
| `-clear` | `c` | — | Empty the queue and its mirror, reporting the removed songs (or "already empty"). |
| `-remove` | `rm` | `<link or search text>` \| `--pos <positions>` | Remove **all** queued songs the argument names, at the narrowest tier anything reaches: what was typed, one song of a collection, a whole collection, or a song wherever it was queued ([Remove matching](#remove-matching)). Reports the removed positions and names which tier matched. Consume-rest, so a multi-word search works. Without an argument, prints usage. `--pos 3` or `--pos 3, 5` removes by queue position instead — spaces or commas, a `#` allowed as the replies print it, read when the command runs, and bounded by the queue rather than by the ten rows a listing renders |
| `-now` | `np`, `rn`, `nowplaying` | — | Display the now-playing embed, rebuilt live for the current song. |
| `-queue` | `q` | — | Display the next 10 songs with per-song ETA. |
| `-history` | `h` | `[--limit N]` | Display the last N played songs (default 10, max 50). Served from the capped Redis list alone, in both archive modes — see [History read path](#history-read-path). |
| `-leaderboard` | `lb`, `top` | `[--days N]` | Top 10 listeners and top 10 songs for this server, ranked by total listening time; `--days` scopes both boards to a rolling window. Aggregated from the Postgres archive (the first production reader of it) behind a 60 s Redis cache; replies with a notice when the archive is disabled. |
| `-analytics` | `an` | `[--days N]` | Six-panel chart of this server's listening (plays per day by source, weekday x hour heatmap, listening time, per-play completion by source, song-length mix, queue-wait percentiles) plus top listeners/artists/songs. Postgres-only, like `-leaderboard`, and gated on the archive the same way. `--days` is an **allowlist** of 7/30/90/365 — a free-form range would defeat its own cache; the window is N COMPLETE UTC days, so today is excluded and the answer is immutable until midnight, which is when the Redis cache expires. Rendered in a worker process; every render failure degrades to the embed-only card. One in flight per guild, and one run per guild per 30 s — the two cover different axes, so neither substitutes for the other. See [Analytics rendering](#analytics-rendering). |
| `-volume` | `v`, `vol`, `sound` | `0–100` | Set playback volume (usually takes effect two songs later — see the prefetch note below). Persisted to Redis. `-settings volume` shows and changes the same saved level, and accepts the same voice gate. |
| `-ping` | `latency`, `l`, `delay`, `health`, `status` | — | Live-editing service-health dashboard: probes Discord, Redis, Spotify, the Postgres archive and the OTLP endpoint, and reports the bot / yt-dlp / FFmpeg versions. One in flight per guild. |
| `-debug` | `dbg` | `[--enable \| --disable]` | Live-editing diagnostic snapshot: what is running and how it is configured, against `-ping`'s "are my dependencies up?". Public blocks are versions and this server's player/voice state, with a `settings` row naming each setting changed here (`leave-when-idle 10:00 (1 changed)`); build, configuration, runtime, storage and health checks are **bot-owner only**. `--enable`/`--disable` toggle per-guild debug mode (adds a trace/timing/runtime footer to every embed the bot sends in that guild, the live Now Playing card included) and require **Manage Server**. The choice persists to `guild:{id}:config` and outlives restarts; a guild that has never set one follows the host's `DEBUG_MODE`, or the operator's `-settings bot debug-default` until restart. Observation-only, and exempt from `cog_before_invoke`'s `get_mp()` for that reason. One in flight per guild. |
| `-settings` | `config`, `cfg`, `prefs` | `[bot] [<setting> [<value> \| reset]]` | This server's settings (volume, loudness, when to leave voice, the Now Playing bar, the lookup notice and playlist card, the debug footer): the card, one setting in detail, a change or a reset. Anyone can view; a change needs **Manage Server**, or for `volume` `-volume`'s voice gate, or the bot's operator. `-settings bot` shows and changes the bot-wide settings, for the operator alone, and a server write of a key that is also bot-wide (`np-refresh`, `slow-notice`, `queue-progress-delay`) names the bot form to the operator. Key first, one line, every word used: `-settings debug on for the staging bot` is refused rather than read as `debug on`. Writes go through `GuildSettings` under its per-guild lock, each Redis call bounded at 2 s, so there is no `max_concurrency`. |
| `-jump` | `j` | `<position>` | Skip to the song at that `-queue` position: `queue_remove_positions(1..N-1, through=N)` takes out what is before it, with the target judged in the same mutex hold, then `stop_live` unparks and stops the song read before the removal, so the target plays next; a song that ended during the removal (the prefetch settle can take a whole extraction) already let the loop start the next one, and is not stopped. Refused before anything moves when N is past the end or nothing is playing; a #1 the loop is starting is kept and named, and then nothing is stopped. Not under the place lock, like `-remove --pos`: the prefetch settle can outlast its bound, so a `-play --next` landing in the same moment plays first. |
| `-help` | `commands` | `[command]` | Man-page-styled embed help: the full command list, or detailed help for one command (`-help play`). Aliases resolve too (`-help np`). Rendered by `MusicHelpCommand` (`help.py`). |

**Permission model:**

Every command that touches playback is gated by `@commands.before_invoke(validate_commands)`. The read-only ones are not: `-ping` and `-leaderboard` answer without the author being in voice (and `-help` is a `HelpCommand`, not a cog command at all). `cog_before_invoke` runs first for all of them: it binds structlog contextvars (`guild_id`, `user_id`, `command`), opens a `command.{name}` OTel span (closed in `cog_after_invoke`), creates the guild's `MusicPlayer` if needed, and refreshes the persisted `(voice_channel_id, text_channel_id)` pair when the command channel changed. A command carrying `extras={"skips_player_setup": True}` — today `-debug`, `-analytics` and `-settings` — returns after the span and the contextvars and skips both the `get_mp()` and the channel-persistence steps: a command that reports on a guild's player must not manufacture one to look at, creating it would also start a restore and a 300 s gate timeout on an idle guild, and `get_mp()` would re-home an existing player's Now Playing card to the channel `-settings` was typed in. `validate_commands` then checks:
1. The author is a `discord.Member` (not a `discord.User`)
2. The author is in a voice channel
3. For non-`play` commands: the bot is in the same voice channel as the author

`-help` (and the `--help` flag on any command) is exempt from the voice-channel gate: the help command carries no `before_invoke(validate_commands)`, and `--help` short-circuits in `invoke()` ahead of it — so help is always reachable, even from outside a voice channel. `-play --now` and `-play --next` are gated MORE strictly than a plain `-play`: the same-channel exemption is lifted for both, since one stops what another channel is hearing and the other decides what it hears next. Appending is what the exemption was for, and neither appends. `-join` is exempt only while no human is in the bot's channel: the rule protects listeners, so an empty channel gives the bot up and `-join` moves it, queue and song included.

**Who counts as the bot's operator** is discord.py's `Bot.is_owner`, asked through `util.is_operator`. discord.py calls `application_info()` once: the application's owner, or, for a team-owned application, every member whose role is Admin or Developer. A successful lookup is cached until restart, so a developer removed from the team keeps the operator's reach until then. A lookup that raises caches nothing, and discord.py retries its 5xx for up to ~25 s, so `is_operator` remembers the failure for 60 s (`OWNER_LOOKUP_RETRY_SECS`) and answers False without asking. It fails closed and never raises: an unreachable owner is not an owner.

`-settings` carries no `validate_commands` and checks inside its body, cheapest first. A server setting needs `manage_guild`; `volume` also accepts `check_voice_permissions(author, voice_client, "volume")`, the gate `-volume` runs, so a listener who could `-volume 50` can `-settings volume 50` (and a member in any voice channel while the bot is in none); then `is_operator`. A bot-wide setting is the operator's alone, and nothing bot-wide — card, detail, typo suggestion or range — is rendered for anyone else. In a DM anyone else is told settings are per server; the operator gets the bot card for `-settings` or a `bot` request, and is asked to name `bot` for anything else. The prefix is a bare `-` with `strip_after_prefix`, so a markdown list item such as `- settings page is broken` dispatches: a message with whitespace after the `-` whose parse is refused as too much, a bad shape, an unknown name or a reset without a setting gets no reply at all, only a DEBUG line and `settings.refused=bullet_shape` on the span.

**Supported `-play` inputs:**

| Input format | Example | Resolution path |
|---|---|---|
| YouTube watch URL | `https://youtube.com/watch?v=...` | `YTSource(url=...)` → `yt_source` (unified full extraction). A link never resolves flat: its cost is the watch page, which nothing skips without failing YouTube's bot check |
| YouTube short URL | `https://youtu.be/...` | `YTSource(url=...)` |
| YouTube URL with timestamp | `?t=120` | `YTSource(ts=120)` → seeks via FFmpeg `-ss` |
| `--timestamp` / `-ts` flag | `-p -ts 1:32 <url\|search>` | A leading option, taken off by `split_play_args` before `parse_input` sees it, so the origin `-remove` matches on is the song alone. `parse_start_offset` accepts the clock form (`1:32`, `2:04:30`) on top of everything `t=` takes — a second parser, so widening the flag cannot change what a pasted `?t=` means. Applied in `queue_source`, and the only start offset a search, a Spotify track or a SoundCloud link can carry. Beats the link's own `t=` (`effective_start_offset`), is refused at or past the resolved song's duration, and is refused for a collection that names no track (`start_offset_refusal`) |
| YouTube playlist URL | `.../playlist?list=...`, or any `watch?v=…&list=…` | `YTSource(type=PLAYLIST, collection_id=...)` → `YTDL.yt_playlist` (flat extraction) → N `QueueObject`s. `_YTDL_PLAYLIST_OPTS` uses `extract_flat="in_playlist"`, not `True`: a watch URL resolves to a `url_result` pointing at the playlist, and `True` stops at it with no entries |
| …carrying `&index=N` | `watch?v=…&list=…&index=4` | 1-based start position — `_apply_playlist_index` drops the N−1 tracks ahead of it. N past the end raises `PlaylistIndexError`, whose `user_message` names both the requested index and the real length (rendered by `_command_error`, like the yt-dlp user-facing errors) rather than enqueueing nothing. `--now` starts the playlist at that track instead of the first. A `t=` on the same link — or a `--timestamp` beside it — applies to the queued head only when it is the `v=` video (`_apply_playlist_timestamp`), since one offset cannot belong to N tracks |
| YouTube search string | `never gonna give you up` | `YTSource(ytsearch="ytsearch:...")` → `yt_source(flat=True)` for an ordinary placement: one search POST for identity, the stream URL extracted later by the enqueue prefetch |
| Spotify track URL | `https://open.spotify.com/track/...` | `SpotifySource(type=TRACK)` → `Spotify.track()` → YouTube search |
| Spotify playlist URL | `https://open.spotify.com/playlist/...` | `SpotifySource(type=PLAYLIST)` → `Spotify.playlist()` → N queue items carrying their `search` ([one queue item](#one-queue-item)) |
| Spotify album URL | `https://open.spotify.com/album/...` | `SpotifySource(type=ALBUM)` → `Spotify.album()` → N queue items carrying their `search` ([one queue item](#one-queue-item)) |
| Any other Spotify link | `https://open.spotify.com/artist/...`, a type with no id, an id that is not base62 | `UnsupportedSpotifyLinkError` — never a `ValueError`, which `parse_input` would turn into a YouTube search for the link. A leading `/intl-xx/` locale segment is dropped first |
| SoundCloud URL | `https://soundcloud.com/...` | `SoundcloudSource` → yt-dlp directly |

---

## Configuration

**Environment variables.** The operator can override the knobs [Settings resolution](#settings-resolution) lists with `-settings bot`, at runtime and within a chat range; a stored override wins over the variable until it is reset.

| Variable | Required | Description |
|---|---|---|
| `DISCORD_TOKEN` | Yes | Bot token from Discord Developer Portal |
| `SPOTIFY_CLIENT_ID` | No | Spotify app client ID. Set both or neither: without them Spotify links are refused and everything else works |
| `SPOTIFY_CLIENT_SECRET` | No | Spotify app client secret |
| `REDIS_URL` | No | Redis connection URL (defaults to `redis://localhost:6379`) |
| `POSTGRES_URL` | While the archive is enabled | Durable-tier DSN (e.g. `postgresql://musicbot:musicbot@127.0.0.1:5432/musicbot`). `HISTORY_ARCHIVE_ENABLED` decides whether the Postgres tier runs, never this variable: enabled, startup refuses without it; disabled (the default), it is ignored |
| `ENVIRONMENT` | No | Deployment environment label; default `development`, and `main()` infers `production` / the branch slug from git when unset and a repo is present. Stamped on the OTel resource. |
| `NOW_PLAYING_UPDATE_INTERVAL_SECS` | No | Progress-bar edit cadence (default `3.0`, floor `1.0`; sized against Discord's ~5 edits/5 s per-channel bucket). A server's `np-refresh` can only slow it |
| `ANALYTICS_RENDER_DEADLINE_SECS` | No | How long `-analytics` waits for its chart before sending the card without one (default `20.0`). Sized for the cold path, measured in the deployed image at 5.9 s — `import src.main` 3.6 s under forkserver plus matplotlib 2.4 s, against a ~1.0 s render. Bounds the CALLER only: a `ProcessPoolExecutor` cannot cancel a running call |
| `OTEL_SERVICE_NAME` | No | OTel service name (default `discord-music-bot`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | OTLP gRPC endpoint (default `http://localhost:4317`) |
| `OTEL_SDK_DISABLED` | No | `true` disables telemetry entirely (tests set this) |

**Bot configuration** (`main.py`):

| Setting | Value | Notes |
|---|---|---|
| `command_prefix` | `"-"` | Single-hyphen prefix |
| `strip_after_prefix` | `True` | Ignores spaces after prefix |
| `intents` | `discord.Intents.all()` | All intents enabled |
| Bot class | `AutoShardedBot` | Multi-shard within one process; Discord requires sharding at 2500 guilds |
| Context class | `MusicContext` | Installed via `get_context` override — the NP-block attach point |
| Unknown commands | `on_command_error` | Swallows `CommandNotFound`. The prefix is a bare `-` with `strip_after_prefix`, so a markdown bullet in an ordinary message dispatches as a command; without this each one logs at ERROR. It is also what makes a removed command (`-pn`) answer with nothing rather than an error |

**yt-dlp option profiles** (`youtube.py`) — four profiles share `_YTDL_BASE_OPTS` (`quiet`, `no_warnings`, `noplaylist`, `nocheckcertificate`, `source_address 0.0.0.0`, `socket_timeout 30`, `extractor_args: player_client ["default", "-tv_simply"]` and `youtubetab: skip ["webpage"]`, which drops the 878 KB homepage every search and playlist extraction used to open with):

| Profile | Used by | Deltas from base |
|---|---|---|
| `_YTDL_STREAM_OPTS` | `yt_stream` / `prefetch_stream` | `format: bestaudio/best[height<=360]/best`, `check_formats: False` (skips HEAD probes), `retries: 10` |
| `_YTDL_STREAM_SEARCH_OPTS` | `yt_source` (unified single extraction) | stream opts + `default_search: auto` — one call yields identity **and** stream URL, populating both caches |
| `_YTDL_PLAYLIST_OPTS` | `yt_playlist` | `noplaylist: False`, `extract_flat: True` — enumerates entries without per-video extraction |
| `_YTDL_FLAT_SEARCH_OPTS` | `yt_source(flat=True)` | playlist opts + `default_search: auto` — one search POST, no watch page and no player call, so identity only. `process` stays `True`: with `process=False` yt-dlp never iterates the search generator, so no search happens at all |

`rm_cachedir` is deliberately **absent**: yt-dlp's JS-player cache is kept across calls so the signature-decryption JS is only re-fetched when YouTube publishes a new player version. A fresh `YoutubeDL` instance is constructed per extraction call (`_ytdlp_extract`), and it is handed a **shallow copy** of the opts profile — `YoutubeDL.__init__` keeps the params dict by reference and writes into it (`js_runtimes`, `http_headers`, ...), so passing the module-level dicts directly would make them shared mutable state across repeated extractions within a worker process.

**Extraction pool** (`ytdlp_pool.py`, instantiated in `youtube.py`):

```python
ytdlp_pool = YtdlpPool(progress_sink=lambda message: _publish_progress(message))
#                      max_workers from YTDLP_POOL_WORKERS, default 4
```

Extraction runs in **worker processes**, not threads: JSON parsing, signature decryption and format selection are GIL-bound Python, so threads would contend for the GIL and steal time from the event loop serving voice heartbeats.

The sink is the opt-in half: a pool built with one carries a second queue and a thread draining it, so a worker can report progress while `extract_info` is still running (see [Progress out of a yt-dlp worker](#progress-out-of-a-yt-dlp-worker)). Built without one, neither exists.

`YtdlpPool` owns the lifecycle and nothing else — the callable is passed per call (`ytdlp_pool.run(_ytdlp_extract, ...)`), which is what keeps it free of yt-dlp knowledge and keeps `patch("src.youtube._ytdlp_extract")` working in tests. Lifecycle: created lazily (so importing the module never spawns children), prewarmed from `setup_hook`, recycled every `_MAX_TASKS_PER_CHILD` (16) extractions so a worker's resident set never grows into an OOM kill (the chart pool passes `recycle_workers=False`: its one worker would pay matplotlib's import again on every replacement), rebuilt once if a worker dies (`BrokenProcessPool`), and closed from `close()` via `aclose()`, which bounds the join at 10 s. The start method is passed explicitly (`_pool_context`) because setting a task budget otherwise makes CPython force `spawn`, silently replacing 3.14's forkserver default on Linux. A submit after close raises `PoolClosedError` rather than silently spawning a pool nothing would join.

Each worker holds a full CPython + yt-dlp import (~80–120 MB RSS), so the default worker count is deliberately conservative.

---

## System Flows

### Startup and Initialization

```mermaid
sequenceDiagram
    participant OS as OS / Docker
    participant Main as main.py
    participant Tel as telemetry.py
    participant Bot as MusicBotApp
    participant Redis as Redis
    participant Discord as Discord Gateway

    OS->>Main: python -m src.main
    Main->>Tel: setup_telemetry() — must run before any get_logger()
    Main->>Main: assert DISCORD_TOKEN / SPOTIFY_* present
    Main->>Bot: bot.run(token) → connect WebSocket
    Discord-->>Bot: setup_hook (before READY)
    Bot->>Bot: read HISTORY_ARCHIVE_ENABLED, then BOT_SETTINGS_OVERRIDES (garbage aborts)
    Bot->>Redis: create_redis_pool() + get_redis()
    Bot->>Bot: bot_settings = BotSettings(...)
    Bot->>Bot: HISTORY_ARCHIVE_ENABLED? → archive →<br/>HistoryOutboxDrainer.start() (lazy — no PG connection yet)
    Bot->>Bot: load_extension("src.musicbot")
    Bot-)Redis: BotSettings.hydrate_until_read() — spawned, not awaited (bot:{application_id}:config)
    Discord-->>Bot: on_ready (all guilds cached)
    Bot->>Bot: presence = "Playing music"
    Bot->>Bot: MusicBot.on_ready → create_task(_restore_guild) × N guilds
```

`setup_hook` runs after the WebSocket connection is established but before READY is dispatched — Redis is guaranteed available before any command is processed. It reads `HISTORY_ARCHIVE_ENABLED` and then `BOT_SETTINGS_OVERRIDES` before anything else, because both parsers raise on garbage and nothing later would report it as loudly. The bot-settings hydration it spawns never holds startup; see [Settings resolution](#settings-resolution). `setup_telemetry()` runs first in `main()` because it configures structlog before the first `get_logger()` call resolves.

---

### Voice Channel Join

```mermaid
sequenceDiagram
    participant User
    participant Bot as MusicBot (Cog)
    participant MP as MusicPlayer
    participant Redis as GuildRedisStore
    participant VC as Discord VoiceClient

    User->>Bot: -join
    Bot->>MP: cog_before_invoke: get_mp(ctx) → MusicPlayer.from_context()
    MP->>MP: start() → create_task(_restore_state()), create_task(loop());<br/>gate opens only for a CONNECTED client
    Bot->>Bot: validate_commands()
    Bot->>VC: leave_voice(parked client) — only when one is registered but unconnected
    Bot->>VC: channel.connect(timeout=10.0) — skipped if a client is registered
    VC-->>Bot: VoiceClient connected
    Bot->>Bot: join_succeeded(ctx) — else report and return
    Bot->>VC: move_to(channel) — only when connected elsewhere
    Bot->>VC: guild.change_voice_state(self_deaf=True)
    Bot->>Redis: store.set_connection(voice_channel_id, text_channel_id)
    Bot->>MP: open_playback_gate()
    Bot->>User: 👋 reaction + ping embed
```

`self_deaf=True` is always set — the bot does not listen to voice, only transmit. A
PARKED client — registered, its handshake never landed — answers `ctx.voice_client` as
truthy, so `-join` unregisters it first (`disconnect`, forced only while Discord still has
the bot in a channel, see [Voice teardown](#voice-teardown)) and connects a fresh one: one
`-join` is the remedy for a bot that looks connected and is not. `MusicPlayer.start()`
runs in `cog_before_invoke`, before the command body, and opens the gate only for a
CONNECTED client, so the loop cannot consume the queue onto the parked one in between —
its own check is only an `isinstance`, and an open gate there costs a song per iteration.
If the fresh handshake still does not land, `join_succeeded(ctx)` refuses and the reply
says to `-join` again, which replaces the client once more. The move, the deafen,
`set_connection` and the playback gate are held behind it: `move_to` on an unconnected
client sends op 4 and then waits 30s for a state nothing drives, and persisting a
channel the bot is not in makes `on_ready` recover a guild that never connected. A
teardown that cancels the join mid-connect is answered by the join itself, which forces
the clear on its way out — see [Voice teardown](#voice-teardown). `MusicPlayer.start()` sets `_restore_complete` immediately when there is no Redis store; otherwise `_restore_state()` sets it when done, and `loop()` blocks on it before its first dequeue.

---

### -play Command Pipeline

```mermaid
sequenceDiagram
    participant User
    participant Bot as MusicBot
    participant Sources as sources.py
    participant SP as Spotify
    participant YTDL as YTDL
    participant MP as MusicPlayer
    participant Redis as GuildRedisStore
    participant PF as prefetch_stream (bg task)

    User->>Bot: -play <url or search>
    Bot->>Sources: parse_input(url)
    Sources-->>Bot: YTSource | SpotifySource | SoundcloudSource

    alt Spotify album / playlist
        Bot->>SP: spotify.album(id) / spotify.playlist(id) → SpotifyPlaylist, its titles
        Bot->>Bot: _searches_for(titles, rows) → List[QueueObject] (search set)
        Bot->>MP: queue_put(items, prefetch=False)
    else YouTube playlist
        Bot->>YTDL: yt_playlist(playlist_url, author) → List[QueueObject]
        Bot->>MP: queue_put(tracks, prefetch=False)
    else Single track (YouTube / Spotify track / SoundCloud)
        Bot->>SP: spotify.track(id)  [if Spotify track]
        Bot->>YTDL: yt_source(requester, search, ts, redis)
        Note over YTDL: checks ytdl:source cache first (24h TTL, refreshed past 1h);<br/>on miss, a search resolves FLAT (ytdl:source only)<br/>and a link takes the unified extraction (both caches)
        YTDL-->>Redis: cache_set("ytdl:stream:<url>", data, ≤1800s)
        YTDL-->>Bot: QueueObject(webpage_url, title, ...)
        Bot->>MP: queue_put([qobj])
        MP->>PF: create_task(YTDL.prefetch_stream(qobj, redis))
        Note over PF: cache-hit no-op for unified-path songs;<br/>the extraction itself for flat-resolved searches,<br/>playlist entries and requeues
    end

    MP->>Redis: RPUSH typed queue entries (SongQueueEntry)
    Bot->>User: 👍 reaction + queued embed (via MusicContext — NP block leads)
```

Playlists (both kinds) enqueue with `prefetch=False` so a 100-track playlist doesn't saturate the extraction pool at enqueue time.

---

### -play --now Interjection

`-play --now` plays a song **immediately**, parking the current one to resume from its exact position afterward. A playlist arrives whole: the head interrupts, `follow_on` sits between it and the resume entry, and the parked song therefore returns after the LAST track — on a long link, in practice never. That is a deliberate call rather than an oversight; the confirmation states it and names `-remove <the same link>`, which takes every track back out at the ORIGIN tier — the `user_input` each one carries ([Remove matching](#remove-matching)).

`-play --next` is the third placement: front-insert, interrupt nothing. It routes through `MusicPlayer.queue_put_next`, which calls `_neutralize_prefetch()` before `put_front` — `loop()` spawns `_prefetch_next_song()` every iteration and its `get_nowait()` holds a claim for the rest of the current song, so a bare `put_front` inserts at `_cursor`, BEHIND that claim, and the song plays second. Nothing may go ahead of the claim (I6 makes the claimed items a prefix because Redis retires them by `LPOP`), so handing it back is the only correct move. It deliberately does not re-spawn the prefetch: `_prefetch_task` is a single slot under a claim-then-null protocol with `loop()`, and a re-spawn racing the loop's own would orphan one task holding a claim nothing settles, drifting `_cursor` permanently.

```mermaid
flowchart TD
    Start(["-play --now url"])
    Live{"a song live?\n(current_song + vc playing/paused)"}
    Fallback["fall back to -play\n(joins if needed; playlists enqueue in full)"]
    Resolve["parse_input + _resolve_interjection_source\n→ (head, follow_on)\nhead.interjected = True"]
    Warm["await YTDL.prefetch_stream(head)\nwarm stream cache BEFORE interrupting\n(head only: N warms mint URLs that expire)"]
    Interject["mp.interject(head, vc, follow_on=…)"]
    Ended{"song ended\nmid-resolve?"}
    FrontOnly["mp.queue_put_next([head, *follow_on])\n(interjected reset)\n'Playing next' notice"]
    Resume["build resume SongQueueEntry\n(is_resume=True, ts=position_secs,\nstart_paused=was_paused)\ninherits played_at + query_source"]
    PutFront["queue.put_front([head, *follow_on, resume?])\n_skip_history_for = stopped song\nvc.stop() → loop picks up head"]

    Start --> Live
    Live -->|No| Fallback
    Live -->|Yes| Resolve --> Warm --> Interject
    Interject --> Ended
    Ended -->|Yes| FrontOnly
    Ended -->|No| Resume --> PutFront
```

Key properties:

- **Resume fidelity**: the parked song's position comes from `position_secs` (the frame counter), stored as `ts` on an `is_resume` `SongQueueEntry`. When the loop dequeues that entry it seeks via FFmpeg `-ss ts` and, if `start_paused`, comes back paused — the interruption is invisible to playback position.
- **Warm before interrupt**: `prefetch_stream` is **awaited** (not fire-and-forget like `queue_put`'s warm-up) so the current song keeps playing through a possible yt-dlp miss rather than cutting to silence before the interjected song is ready. `confirm=True`: a cache hit whose verdict is older than `_PROBE_REUSE_SECS` is probed now, a revoked URL re-extracted, and a PLAYABLE one restamped for the play to reuse — the probe lands before the stop rather than in the silence after it.
- **Nearly-finished guard**: a song with almost no time left gets no resume entry (`resume_position is None`) — it just ends.
- **Stacking**: interjecting on top of an already-interjected song parks it like any other, in front of the tails already waiting, so the queue unwinds LIFO and every parked song returns. Depth is unbounded and recorded on the span as `interject.depth` (the run of consecutive `is_resume` entries starting after the claimed prefix — `_cursor + 1`, not display index 1, because `put_front` inserts behind a dequeued-but-uncommitted item — i.e. parked *plays*, via `GuildQueue.resume_tail_depth`). `ts` is absolute at every level, so a tail of a tail resumes at the position actually reached rather than at its own fragment's start.
- **History once**: `_skip_history_for` holds the parked song's identity so the stop-transition's history step skips it — it is recorded exactly once, when its resume tail finishes. It holds the song object (not a bare flag) because the song can end naturally during `interject()`'s awaits. The same marker is what lets a *teardown* record safely: `cog.cleanup` claims the mid-play song through `MusicPlayer.claim_current_song_for_history()`, which declines when the marker already names it (a parked tail will record the play on `-resume`) and otherwise takes the marker so the loop cannot record it twice.
- **Crash-safe**: resume entries are ordinary persisted `SongQueueEntry`s (LPUSHed to the front of the Redis list), so a crash mid-interjection recovers the parked song from the queue like any other. The same MULTI deletes the state hash's `current_song` (`put_front(..., unpark=True)`), so a restart queues the interrupted song's rest once, from its tail.

---

### -replay

`-replay` (`rp`, `previous`) plays the last song that finished again, from `0:00`:
where `-restart` repeats the live song, `-replay` repeats the one before it. The body
is `src/commands/replay.py`; the cog keeps the declaration, the decorators and the
`except`.

**Which song.** `last_played()` walks newest-first and takes the first song with a
`webpage_url` that `songs_to_pass_over()` does not name. The newest candidate is
`MusicPlayer.ended_unrecorded`: after a song stops, the loop awaits the next song's
prefetch before it writes the history row, and for that whole window — seconds on a
cache miss — the song is neither live nor in history, so without it a `-replay` right
after a `-skip` replays the song before the skipped one. It is offered only when the
loop will record it: not a parked song (its tail records it) and not one that produced
no audio. Then the history cache, read in memory after `await_restore`, because a player
the command itself built is still filling it. The cache holds this process's plays plus
what the restore read, so after a failed restore it can be shallower than `-history`.

Passed over: the live song, since a `-restart` records its fragment and the newest row
can be the song still playing; and every song parked to resume (`is_resume` in the
queue), since it plays again anyway. Without the second, a repeated `-replay` flips
between two songs — W parks A, then V parks the W replay, then W parks V. With it, each
repeat goes one song further back until nothing is left.

**Nothing is resolved.** `replay_item()` builds a resolved `QueueObject` from the
`HistoryEntry`: the row carries `webpage_url`, title, duration, uploader and thumbnail,
and `ytdl:stream` is keyed by that same `webpage_url`. The interrupt waits on one
check while the live song plays: `prefetch_stream(confirm=True)` — a cache GET, or the
extraction on a miss. A replayed song's cached verdict is at least one song old, far
outside `_PROBE_REUSE_SECS`, so the play-time resolve would probe it after `vc.stop()`,
in silence; `confirm` runs that probe first — walking the ladder and re-extracting if
the URL was revoked — and restamps `probed_at`, so the play reuses the verdict. A
song replayed inside the stream cache's window (at most 30 minutes from its
last extraction) costs Redis reads and one probe, and no yt-dlp call unless YouTube
revoked the URL. Re-entering `-play` with the link instead would look `ytdl:source` up
under the canonical watch URL, a key that a search, a Spotify link or a `youtu.be` link
never wrote, and pay a full link extraction — a link's floor, see
[Resolve mode](#resolve-mode) — to relearn fields the row already holds. The row's
`query_source` is carried, since it classifies how the song was found and `webpage_url`
cannot rebuild it; `requester` and the ask-time fields name the caller, as for
`-restart`.

**Where it goes** is decided by what the channel hears at dispatch:

| State | Route |
|---|---|
| a song live, playing or paused | `play_pipeline.interject_resolved()`, the post-resolve half `interject_flow` shares: the two checks above as a gate, `settle_prefetch()`, then `interject()` under the place lock. The live song is parked and resumes after; a paused one comes back playing (`resume_paused=False`, on `-play`'s precedent) |
| connected, nothing live | `enqueue_single(placement=NEXT)`: front-inserted, which with an empty queue is now |
| out of voice, or a join in flight | `_join_then_front_insert()`: `-play`'s cold start without the resolve. Under `defer_playback()`, the guild's one cold join (`PlayRegistry.cold_join`, shared with a `-play` resolving beside it; `-join` runs through discord.py), `join_succeeded` checked, then `enqueue_single(placement=COLD_FRONT)` with the hold released at the insert. A failed join tears the player down through `abandon_cold_start`, and a waiter on a sibling's failed join reports it itself (`join_failed_notice`), since `join()` reports only to its creator. Nothing is resolved on this route either, so the row's `query_source` is kept |

**It is a registered `-play`.** Every route registers a `PlayRequest` and places
through `PlayRegistry.place()`. The same-channel gate applies at dispatch and again at
the insert, as for every command but plain `-play`. A `-clear`, `-stop` or
`-remove <link>` that lands while the stream warms drops it, and it serializes with a
sibling `--now` instead of parking two resume tails for one song.
`max_concurrency(1, guild)` closes the race the lock cannot: two `-replay`s read the same
newest entry before either places, and the second, finding the song the first stopped no
longer live, would front-insert it again. `cooldown(1, 5s, guild)` bounds how fast
repeats stack parked songs; every exit that lands nothing — the two refusals
(`restore_pending`, `no_history`), a drop, a dead stream, a failed join, a stall ahead
of the lock — hands it back. A stall inside the put keeps it: the song may be queued.

**Telemetry.** `bot.replay` records `replay.route` (`now`, `next`, `cold_start`) or
`replay.refused` (`restore_pending`, `no_history`), and `replay.url`. These keys are new
with this command: the old command's `replay.outcome`, `replay.position` and
`replay.stopped` became `restart.*` under `bot.restart`, so a query on either key cannot
mix the two commands.

**History.** A replay is a new play: its own row when it ends, `played_at` stamped
fresh, the caller as requester. A song it parks is recorded once, at its resume tail,
as under any interjection.

### -restart

`-restart` (`rs`) plays the live song again from `0:00`. The body is
`src/commands/restart.py`, as every command body is; the cog keeps the declaration,
the decorators and the `except` that renders the failure embed. The restart flow lives
there too — `restart_current()`, its verdict and `RestartResult` — and drives the player
only through its public methods. The player keeps what its loop reads: the retire
marker and the trace link, both set by `hand_over_to_restart()`. It reuses
`--now`'s skeleton — neutralize the prefetch, front-insert, stop the live song,
let the loop's ordinary dequeue do the rest — and differs in four decided ways.

- **The interrupted play keeps its own history entry.** `--now` suppresses the
  parked fragment's entry via `_skip_history_for` because its resume tail spans the
  whole play. A restart starts at `0:00` and spans none of what was already heard, so
  suppressing here would lose that listening with no row, no log line and no reject.
  Two plays, two rows; `played_at` is stamped fresh on the restart, so the
  `(guild_id, played_at, webpage_url)` dedup index does not collide.
- **The restart is the caller's ask.** `requester` and the ask-time `queued_at`/`queue_position` all
  name whoever ran `-restart`, not the original requester, or `-leaderboard` credits
  a play to someone who did not ask for it. `query_source` and `user_input` stay with
  the song: they classify how the song was *found*, which a restart does not change —
  and so do `source_id` and `collection_id`, so a restarted playlist track is still
  removable by that playlist's link, alongside the tracks the original paste queued
  ([Remove matching](#remove-matching)). `user_input` already reached it at ORIGIN
  before the ids existed; this only widens the same overlap.
- **A paused song comes back playing**, on `-play`'s precedent ("`-play` means
  play") and `-skip`'s: the ask is for the song to sound.
  Nothing sets `start_paused`, so the flag keeps its single `--now` producer.
- **The interrupted song's NP card is retired, not finalized.** A restart is the same
  song, so a bar frozen at the interrupt position would stand directly above the
  restart's own card naming it again. `_retire_np_for` carries the song's identity to
  the loop's iteration end, the way `_skip_history_for` does.

**Liveness.** `MusicPlayer.still_live()` is the single test both `restart_current()`
and `interject()` use before acting on a song, and every term is a window a command
can wake up in:

| Term | Window it closes |
|---|---|
| `current_song is song` | the obvious one |
| `not play_next.is_set()` | the audio thread sets `play_next` two task cancels before the loop clears `current_song`; acting there restarts a finished song and stops the next one |
| `not _stopped_deliberately` | `note_deliberate_stop()` precedes every stop we make (`-skip`, `--now`, `-restart`), and until the loop's next `vc.play()` `current_song` names a song already over — the stopped one, or the next one before it starts. Acting there front-inserts against it: a `--now` landing after a `-restart`'s stop would park a resume tail ahead of the restart, and a `-restart` after a `-skip` restarts what was skipped. The loop clears the flag at that `vc.play()` |
| loop task not done | a torn-down player (`-stop`, the alone watchdog, a voice kick): the voice client is gone, so the stop would land on a disconnected one |

It is checked twice per command — at dispatch and again after the prefetch is neutralized
— because the neutralize destroys the next song's resolved source and a song already
gone needs neither.

**Bounding the resolve.** The restart is resolved through the loop's own
`_prefetch_next_song()`, so the extraction, probe and FFmpeg spawn are paid while the
interrupted song is still playing rather than in the silence after the stop. The wait
is `asyncio.wait({task}, timeout=...)`: it does not cancel the task when the bound
expires, and does not re-raise when a teardown cancels it — `cleanup()` cancels
exactly this task, and a direct `await` would put that `CancelledError` into a command
body whose `except Exception` cannot catch it.

**The stop is a gate, as it is for `--now`.** A copy that cannot play must not stop
what is playing, so the song is stopped only when the copy is certain to be next:
the task in the slot is still the restart's, it has finished, and the claimed head is
the very `QueueObject` the restart inserted (`_restart_result`). Identity, not a URL
match, is what separates the cases that must not stop, because each of them leaves
something at the head:

| `RestartResult` | What happened | The song |
|---|---|---|
| `RESTARTING` | the copy resolved and is held at the head | stopped; the copy plays now |
| `ENDED_FIRST` | the song ended before the verdict | already over; the copy plays next |
| `STILL_LOADING` | the resolve outlived `_RESTART_RESOLVE_TIMEOUT`, still holding the copy | plays on; the copy follows it |
| `STOPPED_ELSEWHERE` | a `-skip` or `--now` stopped the song first (`_stopped_deliberately`) | stopped by that command; the copy is still queued |
| `TORN_DOWN` | the player was torn down (`-stop`, a kick, the alone watchdog) | gone; the copy waits in the saved queue for `-resume` |
| `INTERRUPTED` | another command cancelled the resolve. The verdict runs as the cancel lands, before that command has changed the queue, so it cannot say where the copy ends up | plays on, or is stopped by that command |
| `QUEUED_LATER` | a `-shuffle` or `--next` landed after the resolve finished and put something ahead of the copy, which is still queued — by identity, or as a rebuilt copy carrying `is_restart` | plays on; the copy plays when the queue reaches it |
| `FAILED` | the resolve returned no song and retired the copy | plays on |
| `DROPPED` | a `-clear` or `-remove` took the copy out of the queue | plays on |

**A restart is two traces, and they say so.** One song is one trace, so the interrupted play and its restart are separate traces with the same attribute keys. The interrupted iteration records `song.ended_by=restart`; `player.restart` links to it (`link.kind=restarted_song`); the restarted iteration records `song.is_restart` and links back to it (`link.kind=restart_of`), carried on `MusicPlayer._restart_of` from the stop to the restart's start. `bot.restart` records `restart.outcome` on every exit, the refusals that never reach the player included.

**A `--now` during the restart's resolve inserts no resume tail.** It neutralizes the resolve, which hands the copy back to the head, and `interject()` finds a `-restart` copy of the live song next (`guild_queue.is_restart_of`): the copy already plays the song again after the interjection, so a tail at the interrupt position ahead of it would play the song a third time. The interrupted fragment records its own history row, as with `-skip`, and `--now`'s reply says the song plays again from `0:00` after it. A marker held for the length of `restart_current` could not stand in for this check: the restart's verdict runs as soon as the neutralize cancels its resolve, before `--now` has inserted anything.

Expiring the bound stops nothing: a resolve past it can still fail, and a stop into
it would cut the song off for a copy that never plays.

**Writing the slot.** The front insert awaits an LPUSH, and the song can end inside
it: the loop reads and nulls the slot, claims the copy, and at the copy's start
spawns its own prefetch. So liveness is checked once more after the insert, with no
await between that check and the slot write, and the write goes through
`ensure_prefetch()` — as the loop's and `-shuffle`'s do — which never starts a task
over one already in the slot. Two tasks in the slot is two claims the loop settles
one of: the next song is skipped, or the restart lost, and `_cursor` drifts for good.

**Residual race.** A teardown completing *inside* that resolve leaves the restart on
the queue, so a later `-resume` plays it. The stop is guarded, so nothing is sent to a
disconnected client.

---

### Source Resolution

`parse_input` / `parse_url` in `sources.py` classify the raw input string. It arrives with the leading options already removed by `split_play_args` and reads nothing but what it is handed, which is what makes stripping a flag work at all.

```mermaid
flowchart TD
    Input["Raw input string"]
    Unwrap["unquote, then strip Discord's wrappers\nand trailing punctuation"]
    IsURI{"spotify:kind:id URI?"}
    IsLink{"one token, at most 2,048 chars,\nhttp(s) or dotted host, optional :port, then /?"}
    Host{"host, lowercased"}
    IsPL{"playlist\n(list= param)?"}
    SPKind{"track or playlist,\nwith an id?"}

    Input --> Unwrap --> IsURI
    IsURI -->|Yes| SPKind
    IsURI -->|No| IsLink
    IsLink -->|No| YTS_S["YTSource(ytsearch='ytsearch:...')"]
    IsLink -->|Yes| Host
    Host -->|"youtube.com, youtu.be"| IsPL
    IsPL -->|Yes| YTPL["YTSource(type=PLAYLIST, collection_id=...)"]
    IsPL -->|"No (?t= honored)"| YTS["YTSource(url=..., ts=...)"]
    Host -->|"open. / play. / spotify.com"| SPKind
    SPKind -->|track| SPS_T["SpotifySource(type=TRACK, id=...)"]
    SPKind -->|playlist| SPS_P["SpotifySource(type=PLAYLIST, id=...)"]
    SPKind -->|album| SPS_A["SpotifySource(type=ALBUM, id=...)"]
    SPKind -->|No| Refuse["UnsupportedSpotifyLinkError"]
    Host -->|soundcloud.com| SC["SoundcloudSource(url=...)"]
    Host -->|any other| OTHER["YTSource(url=..., stype=OTHER), for yt-dlp"]
```

**The link test runs in linear time.** `re` holds the GIL for a whole match, so one slow
match stalls discord.py's audio thread, and with it every guild. `_LINK_RE` is anchored
(`re.match` tries one start position), and every quantified run in it stops at a literal
its own class cannot match, so a failing match is linear too. A token longer than
`LINK_MAX_CHARS` (2,048) is searched without being tested. The unanchored `re.search` this
replaced measured 30 ms on a 2,048-character token with no `/` and 140 ms at 4,000, which
one Nitro message can hold; the anchored test measures under 0.2 ms, and
`TestLinkParsingIsLinear` bounds it at 5 ms. Wrappers come off with `str` methods for the
same reason.

What counts as a link:

- **Scheme and host.** `http`, `https`, or no scheme at all, then a dotted host followed by
  `/`. That keeps `will.i.am`, `Dr.Dre` and `98/99` searches. A token whose link does not
  start it (`listen:https://…`, `ftp://…`, `user@host`) is a search.
- **Port.** One to five digits after the host (`http://nas.lan:8096/…`). The host alone
  routes the link and is the archive's `query_source`; the page id keeps the port, so two
  servers on one host are two items. A link to a server on your own network still needs its
  host and port in `HOSTGUARD_ALLOW_HOSTS`.
- **Wrappers.** `<link>` (Discord's embed suppression), `||link||`, `[text](link)`, a code
  span and parentheses come off, up to three deep, along with a sentence's trailing
  `.,!?;:`. The unwrap runs before the argument is split into words, because a masked
  link's text can hold spaces.
- **Case.** The host is lowercased before it is compared, and in the link handed to
  yt-dlp too, since its extractors match hosts case-sensitively. The path keeps its case.
- **Spotify.** The `intl-<locale>/` and `embed/` segments, `play.spotify.com`, the legacy
  `/user/<name>/playlist/<id>` path and `spotify:` URIs all name a track or playlist. Any
  other Spotify link raises `UnsupportedSpotifyLinkError`, whose `user_message` the command
  renders. It is deliberately not a `ValueError`, which `parse_input` answers with a
  search, and it is raised before `-play` joins voice or interrupts a song.
- **Share links.** `youtube.com/attribution_link?u=<path>` is routed as the watch path it
  carries, decoded once and only as a path on youtube.com.

**One verdict.** `is_link` answers for `_source_cache_key`, whose key keeps a link's case
because YouTube ids are case-sensitive, and for `-remove`'s fold. Neither can call a token
a link that `-play` searched for, or the reverse.

#### Source identity

Every parse carries two ids, each `""` when the link names none: `source_id`, the one item
it points at, and `collection_id`, the list `-play` expands it into. `YTSource` stores both;
`SpotifySource` and `SoundcloudSource` derive them as properties from what they already
store. Identity follows the route, so a link that queues one song never carries a
collection, whatever its query holds.

| Link | `source_id` | `collection_id` |
|---|---|---|
| YouTube, routed YouTube | the first `v`, or the path id of `youtu.be`, `/shorts/`, `/live/`, `/embed/`, `/v/`, `/e/` | the first `list`, when it is 2–64 id characters |
| a YouTube host routed OTHER (`m.`, `music.`, `youtube-nocookie.com`, `youtubekids.com`) | the video id, read the same way | `""`: the link queues one song |
| Spotify | a track's id | a playlist's id |
| SoundCloud | `user/slug`, or `user/sets/slug` for a set, lowercased, without a private link's `s-` token | `""`: a set queues only its first track |
| `m.soundcloud.com`, routed OTHER | the SoundCloud id, read the same way | `""` |
| any other site | the page: host without `www.`, path without a trailing `/`, the query sorted and without tracking keys, no scheme or fragment | `""` |
| a search | `""` | `""` |

The rules that keep an id honest:

- **A YouTube video id is exactly 11 characters.** yt-dlp plays the first 11 of a longer
  `v`, but that is not what the link names. `embed/videoseries` and `embed/live_stream` are
  11 characters and neither is a video.
- **The first `v` and the first `list` win**, because they are what yt-dlp plays and
  expands, and what `_playlist_cache_key` reads. The playlist route follows `collection_id`:
  a `list` that is not a list id queues the video alone.
- **Case.** YouTube and Spotify ids are case-sensitive and keep their case; SoundCloud
  resolves paths case-insensitively, so its ids are lowercased; another site's path keeps
  its case.
- **Tracking keys.** For other sites only `utm_*`, `si`, `fbclid`, `gclid`, `igsh`, `ref`,
  `is_from_webapp` and `sender_device` are dropped. Anything else can be access rather than
  noise, like Vimeo's `h=`.

**Stamped once, at enqueue.** A queued item carries the same two fields, taken from the
parse of what the user typed — never from what the resolve returned, because a Spotify link
becomes a YouTube URL and a search becomes whatever YouTube ranked first. Every stamping
helper (`yt_source`, `yt_playlist`, `_queue_object_from_identity`, `_searches_for`)
takes the ids as keyword-only arguments with **no default**, so a new call site that
forgets them fails pyright rather than writing a plausible `""`. Nothing is written into `ytdl:source`, `ytdl:playlist` or `SourceIdentity`:
those entries are shared across asks, and a stored id would leak one ask's identity into
another's.

Two ids are read rather than stamped. A collection's tracks each carry the collection's id
and their own: a YouTube walk reads each track's video id off the canonical `webpage_url`
it returned, and a Spotify track's id comes out of the link its own walk row carries, which
is already cached beside the title (a local file has no link and stamps `""`, removable by
the collection link alone). And `QueueObject.played_id` is a property over `webpage_url`
— what the item PLAYS as, which differs from what was asked for exactly when the ask was a
search, a Spotify link or a short link.

**At rest** both ids are written only when non-empty, the one exception to writing every
field: an entry queued before they existed serializes byte-identically, so an LREM keeps
hitting it and no removal during the rollout rebuilds the whole mirror. A JSON null reads
back as `""`. `_rehydrate` interns `collection_id`, `user_input` and `query_source`, since a
restored 10,000-track playlist repeats one value of each.

The playing song's ids ride its parked blob: `SongQueueEntry.to_redis` writes them like
any other entry field, so a crash-recovered head comes back removable by the link that
queued it ([the parked song](#the-parked-song)). An in-flight `-play` carries its parse on
`PlayRequest.source`, so a removal never parses a query twice.

#### Remove matching

**A link removes the narrowest thing it names.** `remove_matcher()` parses one `-remove`
argument into a `RemoveNeedle` — the text as the queue folds it, plus the two ids the link
named — and every candidate is scored against it. The tiers, in precedence order:

| Tier | Needle | A candidate matches when |
|---|---|---|
| `ORIGIN` | anything | its `user_input` equals the needle under the queue's fold: whitespace collapsed, Discord's wrappers and quotes stripped, text casefolded, ids not |
| `ITEM_IN_COLLECTION` | a link naming a song INSIDE an expanding collection (`watch?v=V&list=L`) | `collection_id == L` and (`source_id == V` or `played_id == V`) |
| `COLLECTION` | a link naming only a collection | `collection_id` equals the needle's |
| `ITEM` | any other link | `source_id` equals the needle's, or `played_id` does, or `webpage_url` equals the needle exactly |

The removal runs at **the best tier any candidate reached**, and takes only the candidates
that reach it. The rules around the table:

- **A song link never falls through to `COLLECTION`.** A needle with both ids tries
  `ITEM_IN_COLLECTION`, then `ITEM`; nothing is ever removed at `COLLECTION` for it.
- **A text needle has only `ORIGIN`** — today's search match, so a partial search still
  removes nothing.
- **An empty id never matches**, on either side: two unstamped items share `""`.
- **`ITEM` reaches unstamped items too.** `played_id` and the literal `webpage_url` compare
  read a field every resolved item has, so an entry queued before the identity fields
  existed loses only the two id legs. `played_id` parses a URL, so it is read only for an
  item whose URL holds the needle's id at all.
- **A link that parses but names no id** (`youtube.com/@channel`, a refused Spotify link)
  reaches `ORIGIN` and `ITEM`'s literal leg only.

**Candidates.** The pending items, which are the only ones that can be removed; the claimed
ones (the prefetch's head and the loop's own claim); the playing song, through the
`QueueObject` it holds; and each in-flight `-play`, scored on its query and its
`PlayRequest.source`. One that cannot be removed still keeps a weaker tier from firing —
that is what stops a song's link from removing a separately queued copy while the
collection track it names is playing or claimed. A request is scored at `ORIGIN`, at
`COLLECTION` when the needle names a list alone, and at `ITEM` only when it names one item
and no collection; never at `ITEM_IN_COLLECTION`, because what it will insert is what it
has not resolved yet. So a collection still loading neither holds a song's link back nor is
reached by it: the link takes a separately queued copy at `ITEM`, and the collection keeps
loading.

**One state of the world.** `commands/remove.py` scores the requests (`PlayRegistry.scan`,
a read that drops nothing), the queue, the playing song and the prefetch with **no await
between them**, so the tier it decides on is one snapshot. It scores under the guild's place
lock (`PlayRegistry.between_puts`), so no request is between its checks and its put: a
`placed` request has left the scan, and its put can wait on the queue mutex behind a shuffle
or a song start, so without the lock its songs are in neither place. The wait is bounded by
`PLACE_TIMEOUT_SECS`, the put's own bound. Still under the lock it drops the requests that
reach that tier; then it calls `queue_remove(needle, tier)`, which settles the prefetch only
when the claimed head matches THERE, and judges an item queued since the score by the same
tier. The prefetch's head is scored in the form its cancel would requeue: a completed
prefetch's song, or what a running one already resolved its claim to.

**The offer.** A removal at `ITEM_IN_COLLECTION` says how many of the collection are left
and offers a link that removes them, scored against the guild as it stands after the
removal: the playlist page, or its spelling without `www.` when a paste was typed as the
page and would match it at `ORIGIN`. When every spelling was pasted the reply gives only
the count.

**`ORIGIN` is text, not a paste.** Two pastes typed identically are one origin: the undo
the bot prints after `-play --now <playlist>` takes every song queued by that exact text —
another person's identical paste, and a resume tail whose song came from one. Telling them
apart needs an identity per paste on each queue item.

`test_yt_dlp_reads_the_same_video_id` compares the video id with `YoutubeIE.get_temp_id` on
canonical links only. A disagreement is an xfail rather than a failure, since a yt-dlp bump
is usually urgent and an id read differently need not change what plays.

#### Short links

`-play` reads a `spotify.link`, `spotify.app.link` or `on.soundcloud.com` link as the link
it stands for. `short_links.resolve_input` wraps `parse_input` at its two call sites
(`commands/play.py` and `play_pipeline.interject_flow`), both before any voice join or
interruption: when the parse is one of those hosts with a lone code for a path, the code is
resolved and the target is parsed as if it had been typed. The ask's `user_input` keeps the
short link as typed, so a re-paste still matches at ORIGIN; the source, and so
`query_source`, come from the target. Stored strings never resolve: no queued item, cache
entry or history row reaches the network.

Resolving one fetches a URL a user supplied, so each constraint is part of the feature:

| Short host | Accepted `Location` host |
|---|---|
| `spotify.link`, `spotify.app.link` | `open.spotify.com` |
| `on.soundcloud.com` | `soundcloud.com`, `m.soundcloud.com` |

- **Allowlist.** An exact match on the host the parser lowercased. No other host is ever
  requested.
- **Target.** Always `https://<host>/<code>`, rebuilt from the parse. The path must be one
  segment of 1–32 letters and digits; the input's scheme, port, userinfo and query are never
  used.
- **One request.** `allow_redirects=False`, a fixed non-browser user agent (a browser one
  gets `spotify.app.link`'s HTML page with the target inside a script), 3 s total, the body
  never read.
- **Session.** Its own `aiohttp.ClientSession` with `DummyCookieJar`, for the stream-probe
  session's reason. `MusicBotApp.close()` closes it as a guarded step, and like the probe
  session it is never rebuilt after that.
- **What resolves.** Only a 301, 302, 303, 307 or 308 whose `Location` is at most 2,048
  characters and is an `https` link, with a path, no port, no userinfo and no whitespace
  or control character, to that shortener's accepted host — matched on the whole host, so
  a registrable neighbour like `notopen.spotify.com` is not one. The path and the
  whitespace are part of the test because a target with no path, or with a space in it,
  is not a link to `parse_input`, which answers with a YouTube SEARCH for the text: that
  would play an unrelated video and cache it as resolved for a day. Anything else is
  **dead**, including the 200 with no target that about half of sampled `spotify.link`
  codes return. A timeout, a network error, a 429 or a 5xx is
  **failed**: there was no answer to judge.
- **Concurrency.** A process-wide semaphore, `SHORT_LINK_CONCURRENCY` wide (4), rebuilt when
  the running loop changes, so a pasted burst cannot fan out into a burst of requests. One
  budget — twice `SHORT_LINK_TIMEOUT_SECS` (3s), read per request — covers the wait for a
  slot AND the request, because the caller is holding a `-play` open with nothing on screen
  but a typing indicator, and only the request used to be bounded. Both are
  `-settings bot` knobs; the semaphore cannot be resized, so its spec says "after a restart".
- **Cache.** `shortlink:v1:{host}/{code}` holds the target for 24 h, a dead marker for 1 h,
  and a **refused** marker for 1 min when the shortener itself said no (429 or 5xx): that is
  the one answer meaning stop asking, and without it a re-paste re-asks at the gate's full
  rate. An answerless failure — a timeout, a network error — is still never written, so one
  blip cannot break a working link. A stored target is re-checked against the accepted set
  before it is used, so narrowing that set takes effect at once rather than a day later. The
  code keeps its case and the query never reaches the key. With no Redis, every resolve is a
  request.

`-remove` resolves one too, through `resolve_needle`, which answers with the target's PARSE
rather than a source to play: the needle's ids come from what the link leads to while its
text stays what was typed, so the tiers reach the song and ORIGIN still reaches the paste
that queued it ([Remove matching](#remove-matching)). A code that leads nowhere names
nothing to match by id, and the reply says whether it was dead or unanswered; the span
carries `remove.short_link`.

When a code does not resolve, an `on.soundcloud.com` link is parsed as typed and handed to
yt-dlp, whose SoundCloud extractor follows the redirect itself. A Spotify short link fails
the command with `UnresolvedShortLinkError`, since yt-dlp cannot play Spotify; its
`user_message` says whether the link led nowhere or the request did not complete. A target
that is itself refused, an artist page say, fails as that link typed in full would.

Telemetry: a `shortlink.resolve` span carrying `shortlink.host`, `shortlink.status` (0 when
no answer arrived, and on a cache hit), `shortlink.cached`, `shortlink.outcome`
(`resolved`, `dead`, `failed`) and, when a redirect named a host the accepted set does not
take, `shortlink.rejected_host` — otherwise a shortener moving where it points reads only as
"short links stopped working".

Spotify sources are converted to YouTube searches before any audio work:

- **Track**: `Spotify.track(id)` → a `SpotifyTrack` → `YTDL.yt_source()`, which resolves
  it as a search, flat when the placement allows one
- **Playlist**: `Spotify.playlist(id)` → `SpotifyPlaylist` → its `titles` →
  `play_pipeline._searches_for()` wraps each as a `QueueObject` whose `search` is the term
- **Album**: `Spotify.album(id)` → the same `SpotifyPlaylist`, plus its artists and cover
  → the playlist's path from there

#### Which recording a Spotify track resolves to

A title search finds what YouTube ranks first for it, which for anything well known is the
music video — a different edit, often with a film intro before the music:

| Term | First result | Length |
|---|---|---|
| `ytsearch:Shape of You Ed Sheeran` | Official Music Video | 263 s |
| `ytsearch:"GBAHS1600463"` | the label's art track | 234 s |
| Spotify's own duration for the track | | 233 s |

So `_search_terms` (src/youtube.py) builds a ladder, and `yt_source` walks it: the ISRC
first when the ask has one, the title behind it. The ISRC is a recording's identity, which
YouTube indexes on art-track uploads; it is quoted, because unquoted the code reads as
loose tokens. It can also find nothing — no art track, or nothing indexed — and the title
term behind it is what makes that harmless. Each term caches under its own
`ytdl:source:` key, so a fallback is spent once per track per TTL.

Where the ISRC comes from, and where it does not:

- A **full** Spotify track object carries `external_ids.isrc`. `/v1/tracks/{id}` returns
  one, and the playlist walk asks for it inside its `fields` mask.
- An **album**'s items are SIMPLIFIED track objects, which carry no `external_ids` at all.
  `_page_isrcs` batches one `/v1/tracks?ids=` request per page of 50 to fill them in,
  best-effort like the album's name: a failure there leaves every track resolving by
  title, which is what the walk did before.
- Anything malformed is refused by `_ISRC_RE` rather than searched, because a code that is
  not one finds nothing and costs a round trip.

**An ISRC answer at the wrong length is declined.** The ISRC names one recording, so an
upload more than `_MUSIC_DURATION_TOLERANCE_SECS` (10 s) from Spotify's length is
mis-tagged, and `yt_source` moves on to the title term, setting
`ytdl.isrc_length_mismatch`. Measured 2026-10-06: `ytsearch:"INS172203702"` (Kesariya,
268 s) answers with the art track or, in 1 of 8 calls, a 176 s clip a compilation
channel tagged with the same code. The title term is not held to the length: it is the
ladder's last word, and its processed single result is what the ask always got. The
declined answer stays cached under the ISRC's key, so a repeat pays one Redis GET to
decline it again. Widening the flat ISRC search to three results and picking by length
was not done: it renames every Spotify track's first cache key, and the processed path
cannot widen at all.

The length Spotify reports is the second half of the rule: `select_search_entry` prefers
the entry closest to it, with everything inside `_DURATION_TIE_SECS` of the best treated
as a tie and settled by YouTube's own ranking.

The widening is asked for on the FLAT path, and the flat fallback re-uses the same term, so
a resolve whose flat entry is too thin to play extracts three entries processed rather than
one. A flat POST costs the same for one result as for five (0.51 s measured, either way); a
processed extraction reads every entry it answers with — 3.69 s for three against 1.22 s
for one, and three times the player requests. That is the cost of the fallback choosing the
right recording instead of YouTube's top result, and it is paid only when the flat entry was
unusable. The **dequeue** resolve is not widened at all: `_search_terms` returns the bare
term when `flat` is false, so there is nothing for the length to choose between there.

**A songs-filtered music search as a rung after the ISRC was measured and not built.**
Music search's songs section prints each row's artist and length in one POST (0.50 s
median, the same as the widened title search's 0.52 s), so it could pick by artist and
Spotify's length before any resolve. What it could add depends on how often the ISRC rung
misses, so that was measured first, on 2026-10-06, over 118 tracks — the first eight of 12
albums across genres and languages and of 3 user playlists (indie, Bollywood, J-pop):

| | tracks |
|---|---|
| carried an ISRC | 118 / 118 |
| ISRC search answered | 111 (94 %) |
| … within `_MUSIC_DURATION_TOLERANCE_SECS` of Spotify's length | 110 |
| today's ladder (ISRC, else the length-matched title search) within tolerance | 116 (98 %) |
| ISRC missed, songs search would have picked within tolerance | 7 / 7 |
| outcome a songs rung would change | 1 (a 174 s upload against Spotify's 187 s) |

One rung for one track in 118, paid by every miss: not built. The other miss of the two
is an ISRC hit at the wrong length (a 176 s upload for a 268 s recording), which the
ISRC length check above now declines in favour of the title term. Script and per-track data: `docs/ytm_research/isrc_measure.py`,
`isrc.json`.

### The music search fallback

A signed-out `ytsearch` can come back EMPTY for a query that has results. When the top
of the result set holds age-restricted content, YouTube withholds the whole page from an
anonymous client: `estimatedResults: "0"`, no `videoRenderer`, and a
`backgroundPromoRenderer` reading **"Confirm your age" / "These results may be
inappropriate for some users."** with a `Sign in` call to action. Measured, `xvi akiaura`
is walled while `akiaura xvi` answers with results in the tens of thousands — the two orderings rank
differently and only one surfaces a restricted item. It is not a rule about word order or
leading tokens: `xvi drake`, `xiv drake`, `xv drake` and `xvii drake` are all walled
while `xvi sace`, `xvi song`, `xvi lonown` and `xvi taylor swift` answer normally, and
`xvi drake` returning zero against `drake`'s 64.6 million is what proves the zero is not
semantic.

**Nothing in what yt-dlp returns says so.** The result is `entries: []`,
`playlist_count: 0`, no warning and no error — identical, but for the query string, to a
query with no matches (compared field by field on 2026-10-05, walled and genuine). The
raw page does differ — a genuine miss carries a "No results found" promo where the wall
carries "Confirm your age" — but yt-dlp's search extractor drops both, and reading it
would mean patching a private yt-dlp method inside the pool worker, against a localized
string. So the bot cannot tell the two apart, and `-play` answered both with "Couldn't
find anything playable for that." for a song that exists and plays.

The wall is one of two ways a signed-out search fails on age; the other answers, and
fails later ([An age-restricted top hit](#an-age-restricted-top-hit)). Music search
answers both.

`music.youtube.com` is not subject to it. So once every term `_search_terms` returned has
missed, `yt_source` makes one more ask, outside the ladder and only for a search:
`_ytmusic_candidate_url` asks music search for the same query — one InnerTube POST, read
by the bot's own parser ([Reading music search](#reading-music-search)) — and hands back
the watch URL of the first result that passes [the relevance gate](#the-relevance-gate),
which then resolves through the ordinary LINK path — one round that fills both the source
and stream caches. Measured: 0.39–0.56 s for the music ask plus 1.06–1.13 s for the
resolve, on a path that previously just failed.

Four properties are load-bearing:

- **One search POST, nothing extracted.** A processed extraction walks the whole result
  set, and the set legitimately contains age-restricted tracks — with
  `ignoreerrors=False` one of them raises for the entire search. Measured: the processed
  form dies on `rQvsCP38DJk` for both orderings, including the one plain search answers
  fine. The ask reads the search response and nothing else; only the one candidate is
  extracted, through the link path.
- **Only videos are candidates.** Music search interleaves album (`MPREb_…`), artist
  (`UC…`) and playlist rows with the tracks. Queued, one of them plays nothing, so the
  parser keeps rows carrying an 11-character `playlistItemData.videoId` (or, for the top
  card, a `watchEndpoint`), and `_music_pick` filters on `ie_key` `Youtube` and the id's
  length again.
- **A LINK never reaches it.** It named one video; a second opinion from another
  corpus would play something the user did not ask for.
- **The candidate has to be the ask.** Music search NEVER answers with nothing — asked
  for something with no matches it returns its loosest associations, so a candidate
  existing is no evidence the ask was found. Measured, before any gate existed:
  `zzzzqqqq no such song anywhere 98765` resolved to an unrelated devotional track and the
  bot played it, which is worse than the failure being fixed. What the gate asks is
  [its own section](#the-relevance-gate). A declined candidate leaves the ask with the
  answer it already had, and sets `ytdl.music_no_match` on the span; an accepted one sets
  `ytdl.music_pick_top` (it was the top-result card) and `ytdl.music_pick_type` (its
  `musicVideoType`: `ATV`, `OMV`, `UGC`…). Every attempt sets `ytdl.music_fallback`;
  `ytdl.search_kind` becomes `music` only when the candidate is the answer, so a declined
  or failed attempt keeps the ladder's kind.

A Spotify ask carries its own length. A result whose length music search printed (the
top card, every songs-section row) is skipped before the resolve when it runs more than
`_MUSIC_DURATION_TOLERANCE_SECS` (10 s) from it, and the candidate's resolved duration is
checked again afterwards (`_music_duration_fits`), which sets
`ytdl.music_duration_mismatch` when it declines. The tolerance is a judgment rather than a
measurement: a re-upload lands within seconds, an edit or an extended cut well outside it.

The queued song keeps the ask's `user_input`, never the candidate's watch URL — that is
the needle `-remove` matches, and nobody typed the watch URL.

**Both legs are best-effort**, under one guard: a failure of either is logged and the ask
keeps the answer it earned. Each has its own way of taking it — an age-restricted candidate
raises yt-dlp's `--cookies-from-browser` boilerplate, which `user_message` shows verbatim
for an `expected` error, and the music ask's own `unsupported` branch names the internal
`music.youtube.com/search?q=…` URL in text a user reads.

Cookies would fix the wall at its source and are what yt-dlp's own wiki recommends for
age-restricted content, but the same wiki warns that using an account "run[s] the risk of
it being banned (temporarily or permanently)" — and the account is the one the bot's
playback then depends on, a worse outcome than the bug. PO tokens do not help: they buy
format access, not age verification. The official Data API's `safeSearch=none` does not
filter results, but `search.list` draws on a bucket of its own, 100 calls a day, so
~100 searches a day.

The song music search found is cached twice: under the candidate's watch URL, by the
link path that resolves it, and under the ask's first term, by `yt_source`. The second is
what a repeat reads first, so a repeat of a walled query is one Redis GET (~2 ms) rather
than the walled search, the music ask and the candidate's hit (~0.85 s and two pool slots,
measured, before this was cached). It is an ordinary `ytdl:source` entry with a 24 h TTL,
marked `"via": "music"` (`_cache_music_answer`), and a marked entry is never revalidated:
the refresh re-runs the ask's own search, which for an age-restricted top hit finds the
very video that failed and would write it back over the answer. So the entry stands until
its TTL. A search that genuinely has no matches pays the music ask and then declines, on a
path that was already failing; nothing is cached for it.

#### An age-restricted top hit

The second failure is a search that answers, with an age-restricted video first. Measured
on 2026-10-06: `yoru ni kakeru yoasobi` and `夜に駆ける` rank YOASOBI's music video
`x8VYWazR5mE` first, and `coffin dance meme` ranked `Er57QHHiE_Q` first; the processed
search failed with "Sign in to confirm your age" in 8 of the research's 9 attempts, while
the flat search returned the same entry with a title and a length. yt-dlp raises the
player's age reason (the request asks for `hl=en`), so the worker classifies it there:
`_classify_ytdlp_error` sets `ExtractionError.age_restricted` when the message carries one
of the reasons yt-dlp's own `_is_agegated` matches. It also unwraps a bare
`ExtractorError`, which `_music_search` raises without `extract_info`'s `DownloadError`
around it.

**A full resolve (cold start, an interjection head, an item at dequeue).** `yt_source`
treats an age-restricted failure of a SEARCH term as a miss of that term: the next term
runs (an ISRC hit that is restricted falls through to the title), and an exhausted ladder
asks music search with the restricted ids in `exclude` — music search ranks the same video
first for `夜に駆ける`, and taking it would fail again. `ytdl.music_fallback_trigger` is
`age_restricted` (else `nothing_found`). When music search declines, the ask fails with
"That search's top result is age-restricted, and I couldn't find another upload of it."
rather than yt-dlp's cookie advice. A LINK to a restricted video fails exactly as before:
it named that video.

**A flat resolve (`TAIL`/`NEXT`).** The flat search makes no player call, so nothing at
enqueue can see the gate: the restricted entry queues, the card names it, and its stream
extraction is the first thing to fail. The search response does differ — the restricted
renderers lacked `inlinePlaybackEndpoint` where the others had one — but that is an
undocumented UI field yt-dlp's flat entry does not carry, and reading it would mean
replacing yt-dlp's `ytsearch` parser; declined. Instead `YTDL.rescue_age_restricted`
runs where the stream fails, in two places:

- `prefetch_stream`, the enqueue-time warm `queue_put` spawns. It returns the re-pointed
  item, and `_warm_stream` swaps it into the queue's slot (`GuildQueue.replace_item`) —
  seconds after the card, while the song is still waiting its turn.
- `yt_stream`, for the loop's one-ahead prefetch and its play-time resolve. The YTDL is
  built on the re-pointed item, so the Now Playing card, `-replay` and play history name
  what plays.

The rescue has to rebuild the ask. A typed search rebuilds from `user_input`, which
`parse_input` reads back into the very term the ask was cached under. A Spotify track
cannot — its `user_input` is the track's link, or its collection's — so every item a
Spotify-shaped ask resolves to (`yt_source` given an ISRC or a length) carries
`resolved_from`, a `SearchAsk` of the term, the ISRC and Spotify's length;
`MusicPlayer._resolve_source` keeps it when it clears `search` and `isrc` at dequeue. It
rides the queue list as `resolved_term` / `resolved_isrc` / `resolved_secs`, written only
when set, so every other entry keeps its bytes and an entry from an older build reads
back without one (and is rescued only if it was a typed search). It is +8 B per
`QueueObject` (216 B). An item with neither — a link — is not rescued. The rescue
excludes the restricted id and the item's own, asks music search with the ask's length
(so the pick and the resolved candidate are held to it, as on the ask's own resolve),
resolves the candidate through the link path (warming its stream), and overwrites the
first source-cache key of both ladders the ask could have taken — the flat `TAIL`
ladder's and the dequeue's, one key when an ISRC leads both — with the marked music
answer. Live, a Spotify item pointed at the restricted `x8VYWazR5mE` (as a cached answer
would leave it) played YOASOBI's art track in ~4.6 s with Redis absent, where it failed. The item keeps everything about the ask — `user_input` (`-remove`'s needle),
`ts`, the requester and the analytics — and changes only its five display fields. When
music search declines, the original failure stands and the song is skipped as before. The
Redis queue list keeps the bytes it holds for the slot until its next rebuild, so a crash
in between restores the restricted URL, and the rescue runs again at its turn.

#### Reading music search

yt-dlp reaches music search through `youtube:music:search_url`, and its parse of the
answer is thin: `_music_reponsive_list_entry` (`yt_dlp/extractor/youtube/_tab.py`) keeps
`flexColumns[0]` — the title — and drops the row's artist, length and `musicVideoType`,
and `_extract_entries` has no branch for `musicCardShelfRenderer`, the **top-result
card**, so the card is never an entry at all (upstream
[#15389](https://github.com/yt-dlp/yt-dlp/issues/15389), open). Verified against the pinned
nightly on 2026-10-06: for `minecraft sweden c418`, `yoru ni kakeru yoasobi` and
`Radiohead - Weird Fishes/Arpeggi` the card held `5w3rRFWzjcM` (C418's "Sweden"),
`by4SYYWlhEs` (YOASOBI's art track) and `LUjGtyYEi90`, and none of the three was among
yt-dlp's entries. For the first, the title-only gate settled on a fan edit further down.

So the worker sends the request yt-dlp would send and parses the response itself.
`ExtractRequest(music_search=True)` routes `_ytdlp_extract` to `_music_search`, which
issues exactly the first page of yt-dlp's own `_search_results` — `ie._extract_response(ep=
"search", default_client="web_music")` on `YoutubeMusicSearchURLIE`, with
`generate_api_headers` — so the client version, the headers, the retry loop, proxies and
the socket timeout stay yt-dlp's. Only `_music_search_entries` is the bot's: a pure
function over the response, tested against recorded answers
(`tests/data/ytmusic_search.json`). It yields the card first, then the rows, each id once,
as flat entries with four more fields — `artists` (the subtitle's artist segment as
shown; an episode's show), `music_kind` (`song`, `video` or `episode`; a songs-section row carries no label
and is a song), `music_video_type`, `music_top` — plus `duration` where the subtitle
prints a clock (the card and every songs-section row; an unfiltered row prints plays or
views instead) and the thumbnail. The request runs in the pool like every other search,
under the same `"music"` single-flight key and the caller's pool slot, and its parse
crosses the process boundary as plain dicts.

Two private yt-dlp methods are on this path, `_extract_response` and
`generate_api_headers`; both are what yt-dlp's own search extractors call, and the first
is what the previous `youtube:music:search_url` route already depended on. The response
shape is the maintenance cost: a renamed renderer makes the parser yield nothing, which
the fallback answers like any declined candidate — the ask keeps the miss it already had —
and the recorded-response tests fail on the next bump. Measured through the real pool:
0.39–0.56 s per ask, the same as the yt-dlp route it replaced.

Weighed and declined:

- **A raw InnerTube client on the bot's own aiohttp session**, outside the pool. Same
  0.48 s and no worker held, but the `WEB_REMIX` client version, headers and retries would
  be the bot's to keep current, where yt-dlp already moves them for every YouTube change.
- **`ytmusicapi`** as a dependency. It parses the same response the same way, so it moves
  the maintenance rather than removing it, and it is synchronous `requests`: it would sit
  in a pool worker anyway, beside a second HTTP stack, a new pin pair and a shared-env
  install.
- **Staying on yt-dlp's parser.** No artist, so the gate could not tell "Not Like Us" by
  Kendrick Lamar from a street clip that names him; and no top card.

#### The relevance gate

`_music_pick` walks the candidates, card first, and takes the first one
`_music_candidate_matches` accepts. Everything is compared as tokens (`_match_tokens`):
NFKC-normalised and case-folded, split at anything that is not a letter, combining mark or
digit — by Unicode category, because the regex word class splits a Devanagari word at its
vowel signs. A run of a script written without spaces (Han, kana, Thai, Lao, Khmer,
Myanmar) becomes its character pairs, so `夜に駆ける` is `{夜に, に駆, 駆け, ける}`; any
other run is one token, kept at `_MIN_MATCH_WORD` (3) characters for Latin letters and
digits — "xvi" is a real ask, and a two-letter word (`u2`) is shared by too much to mean
anything — and `_MIN_MATCH_WORD_OTHER` (2) in any other script, where `좋은` or a
two-letter Cyrillic word carries more. `_MATCH_STOPWORDS` (`the`, `you`, `song`,
`official`…) drop out of both sides.

The ask's tokens split in two. **Artist words** are the tokens of an act the answer
credits whose WHOLE name is in the ask — `_music_pick` splits every candidate's credit at
`,`, `&`, `/`, `feat.` and ` x ` (`_CREDIT_SPLIT_RE`), so `akiaura` is named by
`xvi akiaura` out of "akiaura, LONOWN & DJ Pointless". Whole names, because a songs answer
for `how to tie a tie` credits an act called "tie a tie", and one shared word would have
made "tie" an artist word. The rest are the **song words**. A podcast episode's subtitle
leads with its date, so its credit is the show after it ("Lex Fridman Podcast"). A
candidate:

- **is credited to one of the artist words**, in its artist column — not its title, where
  a re-upload ("Radiohead - Weird Fishes [OFFICIAL VIDEO]" by avalanchealonso) or a fan mix
  names the act it is not. So a cover by another act is a rendition: `yoru ni kakeru
  yoasobi` declines "Yoru ni Kakeru 「夜に駆ける」" by MyReminiscence;
- **carries the song words in its title** — two thirds of them when the ask named an
  artist, half when the candidate is also **corroborated**, and all of them, corroborated,
  when the ask named none. Corroborated means music search backs the candidate itself:
  it is the top-result card, it is credited to the card's artist (read before `exclude`,
  since a restricted card still says whose song the ask is), or its printed length
  matches the one a Spotify ask knows. Without the artist column a title could never
  carry an ask's artist half, so "Not Like Us" failed `Kendrick Lamar - Not Like Us` on
  one word of three and a street clip naming him won;
- **is no rendition the ask did not name, and the rendition it did name**:
  `_MATCH_VARIANT_WORDS` (`karaoke`, `nightcore`, `live`, `remix`, `cover`, `reacts`…) has
  to be the same set on both sides. Measured on 2026-10-06, music search ranked "Snow
  Strippers - Just Your Doll (karaoke)" ahead of the original, and the ranking moves
  between calls, so the gate cannot lean on order;
- **or, corroborated and by the ask's artist, has a title in a script the ask's song words
  are not written in.** `yoru ni kakeru yoasobi` cannot share a token with "夜に駆ける";
  YOASOBI's own top card can still be the answer.

**An ask that names no artist needs music search to back the pick**, because its words
alone are no evidence: every word of `how to tie a tie` is in "How To Tie A Tie", an art
track by Stellar Core, and the gate cannot know the ask is not a song. Music search
returns no card for it, and nothing it ranks is by a card's artist, so it declines. A
title-only song ask keeps its answer through the card: `bohemian rhapsody`'s card is a
live cut the ask did not name, and the studio track below it is by the card's artist.
The kind and `musicVideoType` music search reports were weighed for this and do not
separate the two: the tutorial's namesake is an `ATV` song, and the right answer to
`lex fridman podcast elon musk` is an `episode`.

**Transliteration was weighed and not built.** Matching a romanised ask against a native
title (or Arabic against Latin) needs a romaniser per script, and the ones tried on
2026-10-06 are unsound where it matters: `unidecode` reads kanji as Chinese pinyin
("夜に駆ける" → "Ye niQu keru") and drops Arabic's unwritten vowels ("تملي معاك" →
"tmly m`k", against the credited "Tamally Maak"); the dictionary-backed `pykakasi` gives
"yoru ni kake ru", which still misses the ask's "kakeru" token, and is a new dependency. The
corroborated-card exception above already covers the case that comes up — the act's own
card — so an Arabic or Thai ask whose answer is credited and titled in Latin declines.

Over the research's 46-query set — music search's answers recorded on 2026-10-06 and
replayed through both gates (`docs/ytm_research/gate_eval.py`) — against the title-only
gate: `Kendrick Lamar - Not Like Us`, `kesariya arijit singh`,
`Radiohead - Weird Fishes/Arpeggi`, `yoru ni kakeru yoasobi`, `夜に駆ける`,
`кино группа крови` and `minecraft sweden c418` now take the artist's own recording where
they took a lyric upload, a re-upload, a fan sub, a fan edit or nothing; `joe rogan
experience 2000`, `hbomberguy plagiarism and you`, `kurzgesagt black holes`,
`how to tie a tie`, `among us drip theme`, `markiplier fnaf 1` and `coffin dance meme`
now decline where they took a rap song, a reaction, another band's song, a namesake song,
fan remixes or a cover; every nonsense ask still declines. What the stricter rules give
up, on this set: `blinding lights remix`, `rain sounds 10 hours`, `ocarina of time full
soundtrack`, `tame impala let it happen live`, `hotel california live 1977` and
`creep cover postmodern jukebox` now decline where they took an acceptable upload — all
asks a working `ytsearch` answers, and this path runs only when it does not.

#### What the fallback costs

Measured live on 2026-10-05, per leg: a failing `ytsearch` 0.25–0.49 s, the flat music
ask 0.41–0.49 s (one outlier at 0.83 s), the candidate's resolve 1.06–1.13 s.

- **A genuine miss** pays the music ask on top of what it always paid, because no
  evidence of the wall reaches the bot (above): a full-path miss goes from ~0.25–0.5 s to
  ~0.65–1.0 s before its error embed. A FLAT (`TAIL`/`NEXT`) miss does not: an empty flat
  page is final for its term, because the processed re-search behind it re-sent the same
  search POST and got the same empty page (measured on two walled and two genuine
  queries). So a flat miss is one search POST plus the music ask, where it was two
  search POSTs — about the same. The guild's resolve permits are held per extraction, so
  a burst of failing searches holds them for the music asks too; on the flat path that
  is what the dropped re-search already cost.
- **A walled `TAIL` enqueue** answers in ~1.8–2.1 s, not the ~0.6 s flat budget: the
  candidate resolves processed. An unfiltered row prints plays or views where a length
  would be, and the flat path refuses an entry without a duration; the resolve is also
  what proves the candidate plays before it is cached under the ask. A walled song is one
  that previously did not queue at all, and its repeats are a source-cache hit.
- **An age-restricted top hit, full path** answers in ~3.1–3.4 s (measured, 2026-10-06):
  the failing processed search (~1.6 s, its player call included), the music ask and the
  candidate's resolve — where it used to fail in ~1.6 s.
- **An age-restricted top hit, flat path** still acknowledges at flat speed (~0.4–0.5 s):
  the card names the restricted video. The enqueue warm then pays its failed stream
  extraction (~1.2 s), the music ask and the candidate's resolve (~1.7 s) behind the card,
  so the slot is corrected a few seconds later. Reached at play time instead (the warm
  bound was full, or the item was restored), the same ~3 s is added before the song
  starts — once per ask per day, since the music answer is then cached under the ask.
- **At dequeue**, an unresolved collection item whose ISRC and title terms both miss
  pays up to four extractions — both terms, the music ask, and a candidate declined on
  length — ~2.0–2.6 s at worst, inside `_IN_BAND_RESOLVE_TIMEOUT_SECS` (300 s) with two
  orders of magnitude to spare. The loop's one-ahead prefetch resolves the item while the
  song before it plays, so this is dead air only when the item reaches the loop
  unprefetched.

---

### yt-dlp Pipeline

Every song passes through up to three phases:

```mermaid
flowchart LR
    subgraph Phase1["Phase 1 — Enqueue (unified single extraction)"]
        P1["yt_source(search)\nytdl:source cache (24h), else a FLAT\nsearch (identity only) or, for a link,\nONE full extraction (both caches)\nReturns: QueueObject"]
    end

    subgraph Phase1b["Phase 1b — Eager Prefetch (background)"]
        P1b["prefetch_stream(QueueObject)\ncache-hit no-op after a full Phase 1;\nthe extraction itself after a flat one,\nand for playlists and requeues\n+ hands the item back with its metadata back-filled"]
    end

    subgraph Phase2["Phase 2 — Play (low latency)"]
        P2["yt_stream(QueueObject)\nRedis cache hit → no yt-dlp call\nConstructs YTDL(FFmpegOpusAudio)\nFFmpeg starts reading stream"]
    end

    Phase1 -->|"asyncio.create_task"| Phase1b
    Phase1 -->|"queue.put(QueueObject)"| Phase2
    Phase1b -->|"Redis cache populated"| Phase2
```

**Phase 1** (`YTDL.yt_source`): Checks the `ytdl:source:{normalized query}` Redis cache (TTL 24 h, see [Source-cache freshness](#source-cache-freshness)) before running yt-dlp — repeat plays of the same input skip the 3–4 s lookup. On a miss it takes one of two paths, chosen by the caller through `ResolveMode` (see [Resolve mode](#resolve-mode)):

- **Flat** (`flat=True`, `_YTDL_FLAT_SEARCH_OPTS`) for a search or a Spotify track under an ordinary placement: one search POST yields id, title, duration, uploader and thumbnail — enough for the card and the queue entry — and **no stream URL**, so only `ytdl:source` is written. Measured at 0.65 s against the full path's 2.46 s. An entry the mapper cannot describe as a plain song (live, upcoming, or duration-less) returns `None` and the query falls through to the full path, which produces exactly what it produced before the flat path existed — at the cost of both rounds. `ytsearch:` returns a single entry, so the full path re-fetches the same declined video: `-play lofi hip hop radio`, whose top hit is a live stream, pays ~0.65 s + ~2.46 s and two pool jobs where it used to pay one. A search that answers with no entries at all is the exception: the full path would re-send the same search POST and get the same empty page, so the flat miss is final for that term (see [What the fallback costs](#what-the-fallback-costs)).
- **Full** (`_YTDL_STREAM_SEARCH_OPTS`, hardcoded `process=True` — unprocessed extraction would do no format selection and leave nothing to cache) for every link, every interjection head, every **cold start** (its song plays immediately, so the stream extraction is on the path to audio either way and a flat resolve would only move the failure past the join), and every unresolved item resolving at dequeue: identity plus a selected stream URL, with `_probe_and_cache` writing the `ytdl:stream` entry alongside the `ytdl:source` one. A failed probe skips only the stream write — the song still enqueues on identity.

Returns a `QueueObject`.

**Phase 1b** (`YTDL.prefetch_stream`): Fire-and-forget task spawned by `queue_put` (single tracks only). After a full Phase 1 it is a cache-hit no-op (one Redis GET); after a flat one it **is** the stream extraction, single-flighted with the playback loop's own resolve of the same song, and it runs a full extraction for bare `QueueObject`s that skipped the unified path (playlist entries, requeues). On extraction it strips the yt-dlp payload to `_STREAM_CACHE_FIELDS` (16 fields) before caching (via the shared `_probe_and_cache`, joined through `_start_stream_warm` so a warm yt_source already started is shared rather than repeated — see [Warming the stream cache](#warming-the-stream-cache)), and hands the item back with `duration`/`uploader`/`thumbnail` back-filled (`_enrich_queueobject` returns a `replace()` copy), which `_warm_stream` swaps into the queue's slot for it (`GuildQueue.replace_item`) so queue embeds/ETA improve as prefetches land. Errors are logged and swallowed — Phase 2 recovers by extracting fresh.

**Phase 2** (`YTDL.yt_stream`): Called just before playback. Cache hit → construct `YTDL` with no yt-dlp call; miss → extract and cache.

**Stream URL properties:**
- YouTube CDN URLs have a 6-hour expiry window and are IP-bound (the `ip` field is inside the HMAC-signed `sparams`) — they cannot be reused from a different host
- Cache TTL formula: `min(expire − now − 1800s, _STREAM_URL_MAX_TTL=1800s)`; not written if the result is under 60 s. YouTube revokes URLs well before their advertised `expire`, so the 1800 s cap — not `expire` — is what bounds a fresh extraction's TTL in practice
- Cache lifetime follows the probe verdict. `_probe_stream_url` returns `StreamProbe.PLAYABLE` / `DEAD` / `UNCONFIRMED`; only `PLAYABLE` earns the full ceiling, `DEAD` is never cached, and `UNCONFIRMED` (the probe itself never completed — timeout, DNS, connection refused; also HTTP 429 and 5xx, which say "not right now" exactly as a timeout does) gets `_UNCONFIRMED_STREAM_TTL` = 120 s. That third state is deliberately neither of the others: treated as `DEAD` it would fail songs whenever the probe is blocked, and treated as `PLAYABLE` it writes an unverified URL into a 30-minute entry — not hypothetical, an ISP-embedded CDN edge that accepted no connections made one song unplayable for the entry's whole TTL. It is still cached, because the probe's failure modes are process-wide rather than per-URL: declining the write would stop *anything* repopulating the cache, putting every song through the yt-dlp-then-prefetch extraction twice. 120 s keeps the cache working through a blip while capping a wrong entry at minutes
- An unconfirmed **cached** URL is dropped and re-extracted for a freshly signed one, subject to three brakes. It is **not** re-extracted onto a different edge: measured over six identical re-extractions each of two videos, the CDN host (`rrN---sn-…`) and the selected format (251) came back byte-identical every time, and only the signature and `expire` changed — the `sn-` component is the ISP-local Google Global Cache node and is structurally sticky to the host's network. So the drop cures an early revocation, never an unreachable edge. The drop is **free** — never charged against that budget, so a resolve that discards one entry still has its extraction in hand. It is **suppressed** once `probe_path_looks_broken()` (`_UNCONFIRMED_STREAK_LIMIT` consecutive unconfirmed verdicts) says the probe rather than the URL is the broken component, since deleting every entry then is self-inflicted load. And the **background prefetch declines it** (`allow_reextract=False`): `-clear`, `-shuffle` and `-remove` await that task's cancel, an executor job cannot be interrupted, so a re-extraction there would sit in front of every `-clear`/`-shuffle`/`-remove`
- A **freshly extracted** ladder that probes `DEAD` on every rung is looked up again, up to `_MAX_STREAM_EXTRACTIONS` = **3** extractions in one resolve. YouTube refuses all the URLs of a refused lookup together, and the refusal follows the visitor id it handed that lookup: measured 2027-01-01, 6 of 22 lookups were refused, and within each of 10 visitor ids either every link carried the refused experiment or none did. Each extraction builds its own `YoutubeDL` with an empty cookie jar, so each draws a new id. At that rate one try fails about 1 song in 4, two about 1 in 14 and three about 1 in 50. A song refused every time fails two lookups later than after one try, about 3 s. A video YouTube will not describe at all (private, removed) raises from its first extraction and is not looked up again. The background prefetch (`allow_reextract=False`) spends one

---

### Resolve mode

`ResolveMode` (`src/play_placement.py`) is how a caller says whether a resolve may stop at search metadata. `resolve_mode_for(placement)` maps `TAIL` and `NEXT` to `FLAT_OK` and `COLD_FRONT` to `FULL`; `_resolve_interjection_source` passes `FULL` explicitly, and `MusicPlayer._resolve_source` takes `yt_source`'s `flat=False` default. The function enumerates `Placement` rather than defaulting, so a member added later cannot inherit `FLAT_OK` in silence — a test asserts the mapping member by member.

**A cold start is `FULL` for the same reason an interjection is.** Its song plays immediately, so the stream extraction is on the path to audio either way and flat buys only a faster card; what it costs is the failure boundary. Resolved flat, an unplayable song enqueues, the join lands, the card is sent, and the bot is parked in a channel with an empty queue until the server's idle timeout (5:00 by default).

**Flat for cold starts was weighed and declined, on the failure boundary rather than the clock.** The clock argues for it: a cold search would acknowledge from the flat POST at ~0.65 s instead of ~2.46 s, and time-to-audio is measured materially unchanged (0.65 s + 1.86 s against 2.46 s — see [yt-dlp three-phase pipeline](#yt-dlp-three-phase-pipeline)), so the trade on latency alone is nearly two seconds of acknowledgement for about fifty milliseconds of audio. What it costs is where a failure lands. Two cases separate: a search that resolves to *nothing* raises either way and `abandon_cold_start` runs unchanged, but a head whose **stream** extraction fails later is the new exposure — under FULL the bot never joins and the user is told the song was not queued, under flat the bot has already joined, already sent the card, and answers with `_handle_dead_stream`'s notice before idling out of a channel it entered for one song. Re-creating the boundary means holding the playback gate across the spawned stream extraction and tearing down on failure, which puts a new await inside the cold-start teardown path — the most delicate sequencing in the repo — to buy back a boundary the current code gets for free. Reopen it with that cost in view, not with the latency number alone.

**`FLAT_OK` is on the time-to-audio path in exactly one case, and it is measured, not assumed.** A `TAIL` onto a connected but idle, empty-queue bot has nothing playing behind it, so its flat POST is additive rather than hidden behind a song. The measurement is in [yt-dlp three-phase pipeline](#yt-dlp-three-phase-pipeline): 0.65 s + 1.86 s against the unified path's 2.46 s — the card lands ~1.8 s sooner and the music starts ~0.05 s later. Every other `TAIL` and every `NEXT` is placed behind something already playing, where the prefetch's stream extraction finishes long before the slot is reached and flat is free outright. So the idle case buys nearly two seconds of acknowledgement for a difference in audio that is inside the noise of a CDN round trip, and it needs no fourth `Placement` to carve out.

**It is a parameter rather than an inference, because the input cannot answer it.** Both the command path and interjection resolve through `queue_source` (`src/play_pipeline.py`), so "a search may go flat" would have to carry the exception "unless it is an interjection head" — and `--now <words>` is a search by every test the input itself can offer. `interject()` stops the current song, so its head must be playable before anything is stopped.

**Only a search has a cheap mode.** `YoutubeIE._real_extract` fetches the watch page and the player API whatever `process` and `extract_flat` say, so a link's floor is the full extraction; the search's extra work — search client config, results page, playlist bookkeeping — is exactly what `extract_flat` skips. Skipping the watch page (`youtube:player_skip=webpage`) is what YouTube's bot check catches, measured failing on 3 of 4 videos, because the watch page is where visitor data comes from.

**`process` stays `True` on the flat path.** With `process=False` yt-dlp returns `entries` as an unconsumed `itertools.islice` and never iterates it — no search is performed at all — and `sanitize_info` reduces the islice to its `repr()`, so what crosses the process boundary is a 40-character string. `extract_flat: "in_playlist"` with `process=True` is the configuration `yt_playlist` has always run.

**The flat path may write `ytdl:source`** because `_flat_entry_fields` refuses any entry without a duration, so every entry it writes carries the same five fields the full path writes. The one difference measured between the two is the duration itself: the search renderer's `lengthSeconds` can disagree with the processed value by a second (322 against 321 on one of three live queries), which the enqueue card, the queue listing and the ETA inherit — `play_history` does not: `HistoryEntry.from_song` reads `YTDL.duration_secs`, set from the stream extraction. It derives `webpage_url` from the entry's `id` rather than reading `url`: that string is the `ytdl:stream` cache key, what `-remove` matches, and part of `play_history`'s dedup tuple, so the two paths have to agree on it by construction.

---

### Where the resolve bound is taken

`PLAY_RESOLVE_CONCURRENCY` (`_GuildPlays.resolves`) bounds how many of a guild's admitted `-play`s may hold one of the shared pool's workers. It is acquired inside `_extract_once`, around the job it starts — **not** around the caller's whole resolve.

That distinction is the difference between the bound doing its job and the bound being the problem. A resolve is not all pool work: a repeat `-play` is a `ytdl:source` GET, a re-pasted collection is a `ytdl:playlist` GET, and a Spotify playlist is Spotify HTTP plus Redis and never touches yt-dlp at all. Held around the whole resolve, every one of those queued behind two in-flight extractions in the same guild — the exact request class that should be instant. Held at the extraction, they proceed while the two long lookups run.

A caller that **joins** an in-flight job takes no slot either: the leader is the one holding a worker, and charging its joiners would let one popular link exhaust a guild's budget with jobs that are not running.

**The slot is acquired inside the job, not before the registry write.** Nothing may be awaited between `_extract_once`'s read of `_INFLIGHT_EXTRACTS` and its write, or the single flight is lost exactly when it is worth most: with the semaphore full, every caller for one key reads an empty registry while it queues, and each starts a job of its own. `_gated_extract` holds the slot for as long as the extraction runs, so a queued job is still a registered one and its key still deduplicates.

The slot is passed down as `pool_slot` — through `queue_source`, `yt_source` and `yt_playlist` — rather than read from a registry, because `src/youtube.py` knows nothing about guilds. A resolve reached outside a command (an unresolved queue item at dequeue, a prefetch, a test) passes `None` and is bounded by `prefetch_warm_slot()` or by nothing, as before.

---

### A resolve that has to wait

`PLAY_RESOLVE_CONCURRENCY` decides how many of a guild's `-play`s may hold a worker; this is what happens to the ones that may not. `ResolveSlot` wraps that semaphore and puts a deadline on the **acquire alone** — `PLAY_RESOLVE_WAIT_SECS`, default 120s.

**The extraction inside is deliberately unbounded.** The slot exists to queue expensive work: a 5,547-track playlist legitimately runs 99s, and a deadline covering the job would cancel exactly the resolve the bound was sized for. What is bounded is the stretch before it, which produces no output at all and so cannot be told apart from a bot that stopped answering.

The default is generous on purpose. Every second of that wait can be another guild member's legitimate resolve finishing, and the cost of expiring early is a refusal the user did not need to get — so the deadline is sized to catch a pool that is genuinely wedged, not a pool that is merely busy.

On expiry `ResolveSlot.__aenter__` raises `ResolveWaitExpired`, and **releases nothing**: `__aexit__` does not run for an `__aenter__` that raised, so a release there would hand out a permit the guild never held and uncap the bound. The wrapper is stateless per entry for the same reason one request's resolve can enter it more than once — the count lives in the semaphore, and each `async with` owns only its own acquire.

**The command renders it, not the resolve.** `-play`'s cold path already handles failures around `queue_source` by unwinding a join, and reporting a full pool as a failed join would name the wrong subsystem. The refusal is honest about what did not happen: the request queued for a slot and gave up before any extraction began, so nothing was searched and nothing was queued. Unlike a stalled place (`PlaceStalled`), "try again" here cannot duplicate a song.

`pool_slot` is typed as `AbstractAsyncContextManager` rather than `asyncio.Semaphore` throughout `src/youtube.py`, so the slot can carry the deadline without that module learning anything about guilds. A resolve reached outside a command still passes `None`.

**One guild's exhausted budget is never another's.** `ResolveWaitExpired` is a `util.PoolSlotUnavailable`, the contract between whoever owns a slot and the extraction that holds one: the bound belongs to the CALLER that supplied the slot, never to the shared job that caller happened to start. `_extract_once` single-flights on the URL and the key carries no guild, so publishing a leader's expired wait to its joiners would fail another guild's song — including the playback loop's own in-band resolve, which supplies no slot at all. A joiner that sees it re-elects instead, and retires the failed job at that point rather than leaving it to the job's done callback: that runs through `call_soon`, and a caller joining an already-failed job never suspends, so it would read the same job straight back and spin.

#### Saying so while it waits

`slow_resolve_notice` posts once a request outlives its server's `slow-notice` — `PLAY_SLOW_NOTICE_SECS` (default 6s, above the 1–4s a warm resolve takes) unless the server set its own, 4–60s or `off` — and deletes the message when the request settles: `place()` returns, or the request is dropped (see [Queue progress card](#queue-progress-card)). Both `-play` entry points read that value synchronously from `GuildSettings` as they enter the notice and pass it as the required `delay=`; `off` is `None`, which arms no poster task. It wraps the whole resolve rather than the slot queue alone — a full pool and a slow extraction are the same silence to the user.

No queue position is quoted, because there is no line to be Nth in: requests resolve concurrently and serialize only at the insert.

It sends through `ctx.channel.send`, the same exception `-ping` and `-debug` take — `MusicContext.send` would prepend the Now Playing block and adopt the message as its host, so deleting the notice would drag the live progress bar onto it. Bypassing it also skips debug-mode decoration, so the footer arrives pre-rendered as `debug_suffix`, like the dashboards'. On the cold path it is entered **before** the gate hold so it unwinds **after** it: retracting the notice awaits a Discord call, and an await between the teardown decision and the hold release is exactly what that path may not have.

**Single tracks only, and one per channel.** A collection shows the [queue progress card](#queue-progress-card) instead — two messages for one `-play` is worse than either — and both entry points take the same `if`, the interjection route included. Because `PLAY_INFLIGHT_MAX` is 16 and `PLAY_RESOLVE_CONCURRENCY` guarantees the tail of a pasted burst crosses the delay, `util.channel_claim` gives a channel to one notice at a time. The claim is exclusive and keyed by KIND (a channel showing a card can still show a notice for a different request), and it is taken at the SEND, so a request that settles inside its own delay never denies the slot to a slow sibling. A request that loses the claim asks again every `_NOTICE_RETRY_SECS` until it settles, so its notice posts once the other is taken back; each notice names its query and its requester, so the one on screen is never mistaken for someone else's. The span records `play.slow_notice` (`shown`, `claimed_elsewhere`, `send_failed`).

**The task that posts it is the task that retracts it**, in its own `finally`. A caller cancelled while the send is in flight never learns the message handle, so a delete anywhere else would leave the notice standing with nothing that knows its id. The caller only signals and joins, through `util.join_task`, which re-raises a cancellation aimed at the caller and shields the joined task: `await task` makes the joined task the canceller's `_fut_waiter`, so an unshielded join would cancel the very task it is waiting out, mid-cleanup.

---

### The playlist cache

`yt_playlist` is the most expensive resolve the bot performs — the documented worst case is 99 s for a 5,547-track list, all of it on the reply path — and it used to call `_run_extract` directly: no cache, and no single-flight, so two users pasting one collection ran two of them against a four-worker pool.

It now goes through `_extract_once` under the `"playlist"` profile and caches the result in `ytdl:playlist:v3:{list id}` for `_YT_PLAYLIST_TTL` (15 minutes). `yt_playlist` returns a `YoutubePlaylist`: the tracks, the playlist's `title` (from the extraction's top-level info-dict, which carries it with and without `lazy_playlist`; `None` when absent) and `unavailable`, the count of entries dropped as unplayable.

**Fifteen minutes, not the source cache's day.** A playlist is editable, and its entry count and order are what the callers' `&index=` handling and every "Queued playlist — N songs" line are built from. What the window has to cover is the two cases that actually hurt: the same collection pasted twice in a burst, and a re-paste soon after.

**The key is the `list=` id.** One collection reaches the bot as `/playlist?list=X`, as a watch link carrying `&index=4`, and with a `&t=` on the end. Keyed on the pasted URL those are three entries and three extractions. A URL with no `list=` falls back to itself.

**Entries, not `QueueObject`s.** The requester, the `user_input` `-remove` matches on, and the per-track `queue_position` are all per request — only the five identity fields are shared, stored through the same `_identity_to_wire` the source cache uses. The value is `{"title", "unavailable", "entries": [...]}`, so a hit returns the title and count the miss wrote. Entries yt-dlp could not describe (a null entry, one with no `id`, and one with an `id` but neither a title nor a duration — how a private or deleted video arrives in a flat extraction) are dropped and counted in `_playlist_tracks` **before** the write, so a hit cannot resurrect what the miss refused, and positions still count kept tracks so the drops leave no gaps. A live entry has a title and no duration and is kept; an entry with a duration and no title is kept under its video id. The count rides the span as `ytdl.playlist_unavailable`.

**An empty result is not cached.** A private or unavailable playlist extracts to no entries too, and a quarter of an hour is a long time to answer a retry with the same nothing.

**A Mix is deduplicated; a playlist is not.** A Mix (`list=RD…`) has no playlist page — YouTube marks it `isInfinite` and answers `/playlist?list=RD…` with "This playlist type is unviewable" — so yt-dlp walks it one `next` request at a time, each naming the last video of the previous window. When a window comes back without that video, `_extract_inline_playlist` restarts from the window's top and yields entries it already yielded. One walk of a Mix returned 1,671 entries for 492 distinct videos. `_playlist_tracks` therefore keeps the first occurrence of each video in a Mix, before the cache write, and records the count as `ytdl.playlist_repeats`; a dropped repeat is not counted as unavailable, so a private video a Mix walks past twice counts once. A playlist keeps every entry and records the count alone (`ytdl.playlist_repeats_dropped` says which): YouTube lets its owner add a video twice, and dropping one there would change what they asked for. A curated `RDCLAK5uy_` list shares the Mix prefix but is a playlist — it has a page and a header count, and yt-dlp's tab extractor walks it without repeating — so `_is_mix` excludes it. The cache key is versioned with the value's shape (`v3`: a deduplicated entry list beside the title and unavailable count), so no build reads a value written for another.

---

### Warming the stream cache

A full Phase 1 extraction yields a selected stream URL alongside the identity, and that URL is worth caching — but only once it has been **probed**, which is a network round trip bounded by `config.stream_probe_timeout_secs()` (2 s by default), passed per request. The reply needs the identity alone, so `yt_source` **starts** the probe-and-cache and returns without awaiting it (`_start_stream_warm`). Every link's `-play` gets its confirmation that much sooner.

**The warm is registered, not fired blindly.** `_INFLIGHT_STREAM_WARMS` holds the job under its cache key, and every reader of that cache goes through `_stream_cache_get`, which joins a warm in flight rather than treating the miss as a miss. Without that join the enqueue-time `prefetch_stream` — spawned by `queue_put` moments later — would find nothing and pay a **second full extraction** of the URL the warm is about to write, and a cold start's playback loop would do the same on its way to audio. The join is shielded: the warm is shared, and a cancelled prefetch (every bulk queue mutation cancels one) must leave it running for whoever else is waiting.

**It runs under a span of its own**, `ytdl.stream_warm`, a child of the resolve that started it. The resolve returns without awaiting it, so its span has ended by the time the probe answers, and an ended span drops every attribute written to it — the serving format and the probe verdict among them.

**Nobody is obliged to await it**, so the done-callback retrieves any exception itself and logs it. An unretrieved one would surface at collection time in a task with no caller left to name. The callback also pops the key before any joiner resumes, so a later miss starts a fresh warm instead of joining a settled one — the same ordering `_extract_once` depends on.

**`probed_at` closes the double-probe.** `_cache_stream` stamps the entry when the verdict was PLAYABLE, and `_resolve_playable_stream` reuses that verdict for `_PROBE_REUSE_SECS` (10 s) instead of re-probing a URL the resolve confirmed seconds ago against a signature good for half an hour. Only PLAYABLE stamps: an UNCONFIRMED entry was never confirmed by anything and is probed as before. Inside the window a revocation costs one ffmpeg spawn, which is what `produced_audio` already catches — the same exposure as a URL revoked between probe and first read.

---

### Source-cache freshness

`ytdl:source` entries live for `_YT_SOURCE_TTL` (24 h) and are considered fresh for `_YT_SOURCE_FRESH_SECS` (1 h). Past that, a hit is **still served** — the reply is one Redis GET either way — and a refresh is spawned behind it. The entry is ~200 bytes, TTL'd and therefore eviction-safe under `volatile-lru`, so lengthening it trades storage for exactly the thing the play path is measured on: every repeat of a query inside a day becomes a single round trip instead of a 0.65–2.5 s resolve.

**Only a search is revalidated.** What ages in a source entry is the query → video mapping YouTube's ranking decides; a link's mapping is the link. Refreshing a link would spend a full extraction (its floor — see [Resolve mode](#resolve-mode)) to relearn a `webpage_url` that cannot have changed, and the metadata it would correct is cosmetic. So `_revalidate_source` runs one flat POST, for searches only, and `yt_source` skips it for any query containing `://`.

**The refresh may not raise, and may not drop the entry.** It runs in a task nobody awaits, spawned after the reply has already been served from the entry it is refreshing. A flat result the mapper declines — a live top hit, one without a duration, or no result at all — leaves the stale entry in place: it still names a playable video, which is more than the alternative. Concurrent refreshes of one query collapse in `_extract_once` under the `"flat"` profile, the same single-flight the miss path uses.

**An entry with no `cached_at` reads as fresh, not stale.** It was written by the build before the stamp existed, and it carries that build's 1 h TTL, so it expires before staleness could matter. Read the other way, the first hour after a deploy would revalidate every entry in the cache once.

**The key is case-folded except for a URL.** `"Destiny"` and `"destiny "` are one search and must share an entry. YouTube video ids are case-sensitive, so folding a link's key makes `?v=aBcDeF` and `?v=AbCdEf` collide — and the second play is served the first's song for a day rather than an hour, which is what makes this worth stating.

---

**`_extract_once` is keyed by `_inflight_key(cache_key, profile)`** — `"flat"`, `"full"` or `"stream"`. Keyed by the cache key alone, a flat and a full caller of one query would share a job whose `url` means different things to each: the watch page on a flat entry, the googlevideo CDN address on a processed one. The `"stream"` profile is shared by `prefetch_stream` and the playback loop's `_resolve_playable_stream`, which build identical requests; the key is popped before the result publishes, so the loop's re-extraction after a `DEAD` probe still gets a fresh job.

**Every caller awaits the shared job through `asyncio.shield`, the leader included.** The key carries no guild, so the leader and its joiners are routinely different guilds: a `-play` cancelled by `-stop`, by the place bound, or by its own command timeout would otherwise propagate into the job every joiner is waiting on. The worst landing is the playback loop's `_resolve_playable_stream`, which joins on the `"stream"` profile — a `CancelledError` there is not caught by its `except Exception`, `loop()` re-raises it, and that guild has no player until a restart. Shielding the leader too is what makes the job outlive whichever caller started it; the `done_callback` that pops the key is registered before the first shield, so it runs before any awaiter resumes and a retry starts a fresh job rather than rejoining the one that just settled.

---

### Playback Loop

`MusicPlayer.loop()` runs as a long-lived asyncio task. It first awaits `bot.wait_until_ready()` and `_restore_complete` (so crash-restore finishes populating the queue before the first dequeue). Each iteration is wrapped in a `player.loop.iteration` span — rooted, so a song is a trace — and carries a `claim_outstanding` flag so the exception handler can release a claim no other path settled.

```mermaid
flowchart TD
    Start(["iteration start\nplay_next.clear()"])
    HavePF{"prefetched_song\navailable?"}
    UsePF["current_song = prefetched_song\n(its claim becomes ours)"]
    GetQueue["queue_get() — the server's idle timeout"]
    Timeout["TimeoutError → stop()"]
    Resolve["_resolve_source()\nYTSource → QueueObject\n(its own 300s bound)"]
    Stream["_stream_source() → YTDL"]
    Failed{"YTDL is None?"}
    FailPop["queue.finish_failed_dequeue()\nsend 'Failed…' via send_with_np"]
    Commit{"queue.commit_dequeue()?"}
    Discard["cleared (mid-resolve, or mid-prefetch):\ncommit refused + song.cleanup()"]
    Play["vc.play(song, after=play_next.set\nvia call_soon_threadsafe)"]
    Persist["Redis MULTI/EXEC:\npop_queue_and_start_song(entry,\nbackdated play_start, now_playing)\n(or set_current_song_state for\ncrash-recovered song)"]
    NP["update_activity(song)\n_send_now_playing(song)\n→ progress task starts"]
    Prefetch["create_task(_prefetch_next_song())"]
    Wait["await play_next.wait()"]
    Retire["cancel progress + pause-debounce\nrelease NP host, fire final\n'bar complete' edit\ncancel heartbeat;\nstore.clear_song_end_state()"]
    Collect["prefetched_song = await _prefetch_task"]
    History["history.add(HistoryEntry)\n→ deque + Redis list + outbox (one pipeline)\n+ drainer notify"]
    Done["claim settled at start\ncurrent_song = None\nupdate_activity(None)"]

    Start --> HavePF
    HavePF -->|Yes| UsePF --> Failed
    HavePF -->|No| GetQueue
    GetQueue -->|timeout| Timeout
    GetQueue --> Resolve --> Stream --> Failed
    Failed -->|Yes| FailPop --> Start
    Failed -->|No| Commit
    Commit -->|No| Discard --> Start
    Commit -->|Yes| Play --> Persist --> NP --> Prefetch --> Wait
    Wait --> Retire --> Collect --> History --> Done --> Start
```

Key details:

- **Atomic start transaction**: for a real queue item, `pop_queue_and_start_song` LPOPs the Redis queue and writes all current-song state fields plus the `now_playing` display snapshot in one `MULTI/EXEC` — there is no window where the song is neither on the queue list nor in the state hash. A crash-recovered song (`persisted=False`) was never on the Redis list, so only the state fields are written (an LPOP would drop an unrelated queued song).
- **Backdated epoch**: `play_start_epoch` is stored as `play_start − song.start_offset`. The same offset is passed again as `start_offset`, seeding `last_position_secs` so a crash inside the first heartbeat interval still resumes a `?t=` song at its offset. The backdated epoch now feeds only the legacy fallback.
- **`_prefetch_next_song`** dequeues via `queue.get_nowait()`, resolves + streams the next item while the current song plays. If cancelled (clear/shuffle/remove), it returns the item to the front via `queue.requeue_front()` — the claim goes back with it. If resolve/stream fails, it settles the claim and mirrors it via `queue.finish_failed_dequeue()`; a cancel that lands while that settle waits for the mutex gives the claim back as above, and one during its LPOP marks the mirror stale for the next write to rebuild. The queue keeps the claimed entry, which for a lazy Spotify track is still a search, so the prefetch also records what it resolved to in `_prefetched_head`; while that entry is still the head, Up next, `-queue` and the ETA walks show the resolved song (`_displayed()`). Display only — the queue, its claim and its Redis mirror are untouched.
- **Volume lands a song late, on purpose**: a source's level is baked into FFmpeg's `-filter:a` when it is built, and the prefetch builds the next song one song early, so a `-volume` written mid-song usually reaches the song AFTER next. Rebuilding the prefetched source at the new level was tried and removed: it kills an FFmpeg whose connection to the signed stream URL is already open and re-requests that URL a song later, bypassing `_resolve_playable_stream`'s probe-and-heal. YouTube revokes those URLs routinely, so the reopened request can 403 where the established connection would have played on — trading a level that lands late for a song that does not play at all. `-volume` and `-settings volume` both say so.
- **Every claim is settled exactly once** — by `commit_dequeue()` (the song starts), `finish_failed_dequeue()` (failure), or `requeue_front()` (cancellation, which returns the claim with the item). The loop's exception handler releases a claim no other path settled, tracked by `claim_outstanding`; a claim left standing would keep its item counted as in flight forever and the next release would settle a different song.
- **Resume entries**: an `is_resume` `SongQueueEntry` (from an interjection) replays through the same FFmpeg `-ss ts` seek path as a `?t=` song and honours `start_paused`. The parked song's history add is deferred via `_skip_history_for` so it is recorded once, at its resume tail — see [-play --now Interjection](#-play---now-interjection).

---

### Queue Operations

All queue state lives behind `GuildQueue` (`guild_queue.py`). One deque and an index into it, both **private to the class** — the invariant is structural, not call-site discipline:

| | Holds | |
|---|---|---|
| `_items[:_cursor]` | claimed by a consumer, not yet settled | the "in-flight head" |
| `_items[_cursor:]` | pending | what `get()` hands out |
| `_wake` | `asyncio.Event`, set iff something is pending | maintained only by `_sync_wake()` |
| Redis `guild:{id}:queue` | JSON `SongQueueEntry` | the `is_persisted()` subset, in order |

**The cursor is the boundary, not a per-item flag** — because Redis retires entries by LPOP, so in-flight items are necessarily a *prefix*. This replaced an `asyncio.Queue` plus a parallel `deque` (`_pending` / `_display`) whose agreement was maintained by hand across thirteen mutating methods; the second representation was derivable from the first, and the migration proved it with a runtime assertion before deleting it.

**`get()` waits on a `while`, never an `if`.** Dropping `asyncio.Queue` dropped its cancellation-recovery block — the one that hands a wakeup on when a woken getter is cancelled before claiming. Re-testing the condition replaces it, and covers what that block never did: `Event` wakes *every* waiter, and the prefetch's `get_nowait()` is a real second consumer, so one item can wake two claimants and the loser must find the queue empty again rather than index past the end.

**`_sync_wake()` is the sole writer of `_wake`.** A stale set does not degrade — `Event.wait()` returns without yielding when already set, so `get()`'s wait loop loses its suspension point and the single event loop serving playback, the gateway and every guild stops. Measured at 2 000 001 iterations with 0 other loop ticks.

Every mutation that touches the Redis mirror (put, clear, shuffle, remove, `finish_failed_dequeue`) runs under one bulk-mutation mutex. They rebuild from `_items` and leave `_cursor` alone, so the claimed prefix survives a shuffle/remove during a multi-second resolve and the commit retires the entry it claimed.

**Settling a claim asks the claim, not the item.** `finish_failed_dequeue(item, *, persisted=None)` defaults to deriving the answer from `item`, and `item=None` defaults to popping — right for every ordinary dequeue and wrong for exactly one caller. The playback loop's prefetched branch holds a claim whose item is a `YTDL`, which is not a queue item and cannot be passed; a prefetch really can hold an *unpersisted* claim (a cold-start `-play` front-inserts at cursor 0, ahead of the crash-recovered head, so the prefetch behind it takes that head). So the loop carries `claim_persisted` from the moment it takes the claim through to its outer error handler, and both settle paths — the start transaction's LPOP and `finish_failed_dequeue`'s — read that one flag rather than re-deriving it. Re-deriving is what LPOPed a real entry for a head that never had one, deleting the next queued song with no error and no log line.

`put`/`put_front` return the list they enqueued, which the caller uses to spawn per-item prefetch. They no longer patch what passes through: queue objects arrive complete. `queue_position` is depth **at the insert** — `MusicPlayer.enqueue_depth()` (or `_front_insert_depth`, or 0 for a cold start) read under `-play`'s place lock, the slot the song actually takes — while `queued_at` is taken from the command message at dispatch. Two requests resolving together would read one depth at dispatch; at the insert they read consecutive ones. The quantity the field proxies for is stored exactly beside it as `played_at − queued_at`. `enqueue_depth()` reads `display_size()`, never `qsize()`: a claimed song is gone from the pending count and still ahead of a new arrival, so `qsize()` would undercount by one exactly when a `-play` lands during another song's resolve. The two are now `len(_items)` and `len(_items) - _cursor` — one term apart over the same fields, which is why five tests pin them apart and each half of the swap fails a different subset.

`MusicPlayer`'s thin wrappers (`queue_clear`/`queue_shuffle`/`queue_remove`) settle the prefetch before the bulk mutation reads the queue — a still-running prefetch holds an item from `get_nowait()`, and cancellation returns it via `requeue_front()` so the bulk mutation processes it with everything else. `queue_clear` calls `_cancel_prefetch()`; `queue_shuffle` and `queue_remove` call `_neutralize_prefetch()`, because `cancel_task()` no-ops on a *completed* prefetch, whose claim would otherwise pin its song to the front of the reorder and leave `shuffle()`'s too-few guard counting one below what `-queue` renders — and, for `-remove`, keep the next song unremovable for nearly the whole current song, since `remove()` never touches a claimed item. `queue_remove` settles only when the claimed head matches, as queued or in the form a completed prefetch requeues (a lazy search matches the link it resolved to only there), so an unrelated removal kills no FFmpeg process and repeats no resolve. The removals decide this inside their mutex hold (the `settle` hook of `GuildQueue.remove` and `remove_positions`), not before waiting for it: the Now Playing card, a `-shuffle` or a `-play` can start a prefetch that claims the head during the wait. Both re-fill the slot in a `finally`, and never on a `retired` player: a prefetch started there, whose resolve then failed, would LPOP the queue the teardown saved.

- **Shuffle**: islices the pending tail under the mutex, `random.shuffle`, re-enqueues, rebuilds the mirror. Returns a `ShuffleOutcome` enum. The too-few guard counts `display_size()`, the number `-queue` and `-debug` render, so a refusal quoting 4 cannot land on a queue the user sees four songs in — only the pending tail is reordered, but a claimed head still counts toward the threshold.
- **Clear**: empties the deque, resets the cursor, bumps the generation, returns the removed titles for the report embed. Those two are the whole invalidation signal — a prefetched song the loop holds is discarded because its commit finds nothing claimed. There is no cleared-flag; one existed and was read a whole song too late.
- **Remove**: takes a **needle and the tier to run at** (`RemoveNeedle`, `RemoveMode`), not a URL, and returns a `RemoveOutcome` — the removed items, their 1-based positions, and the `RemoveMode` that matched. The items are in it because a removed entry can be the last record of a song that already played (`MusicPlayer._flush_played`). The policy lives in `remove_matcher()` beside the class rather than inside it, so it is testable without a queue.

**One writer for the mirror.** `_write_mirror(*, removed=())` owns the rebuild-vs-delete-vs-LREM choice for all three bulk mutations; before, each of them inlined its own copy and they disagreed about the empty case. Empty means `DELETE`, not skip — a queue whose every persisted entry just went would otherwise leave the old list behind for the next restore to find. The rebuild is `MULTI/EXEC` (`DEL` + `RPUSH` atomically, so a concurrent LPOP never sees an empty-key window).

`removed` is the LREM shortcut and **only a removal may pass it**: LREM asserts the survivors kept their order, which is false for a shuffle and for any insert.

**The crossover is a COUNT, and `_LREM_MAX_ENTRIES` (16) is the bound that matters.** `LREM key 1 <blob>` scans from the head and stops at its first match, so it is `O(position)` — not `O(1)`. N of them cost `O(N × depth)`, and a rebuild costs `O(survivors)`, which is also `O(depth)`. **The depth term cancels**, so at a fixed N the two curves keep the same order at every depth, and no ratio enters the comparison.

An earlier revision of this section read that backwards — "a ratio, not a count", gating on `drop ≤ survivors / 5`, which has no depth term at all. That admitted N=200 whenever the queue held 1000 and kept admitting it as the queue grew: at depth 1200 dropping 200 it picks LREM at 10.0 ms against a 6.3 ms rebuild. Two independent measurements put the true crossover at 18–50 (`redis:7-alpine`) and 50–150 (native `redis 8.10`), so the cap sits below both rather than splitting them. At 16 the LREM path costs **less than the rebuild it replaces at every depth measured** — 250: 1.1 ms vs 1.8; 1000: 1.7 vs 6.2; 5000: 4.4 vs 31.7; 20000: 15.4 vs 131.2.

That bound is the point rather than a micro-optimisation: the LREMs run inside **one `MULTI/EXEC`**, so single-threaded Redis serves *nobody* for their duration — every other guild's `pop_queue_and_start_song`, every `-history` read, the outbox drain. Staying under the rebuild caps that stall at what the alternative already costs. `_LREM_MAX_SHARE` remains as a shallow-queue guard: below ~80 survivors a full rewrite is under a millisecond, so there is nothing for the shortcut to win. A test pins the cap's *value* against the measurement (`_LREM_MAX_ENTRIES ≤ 18`), because the tests around it size their input from the constant and so move with it.

The shortcut is guarded twice more, because LREM matches on **exact serialized bytes** and nothing else in the codebase promises them. It is skipped outright when a removed blob is byte-identical to a **claimed** item's — LREM takes the head-most equal element, which would be the entry awaiting its commit-time LPOP — and it falls back to the rebuild whenever `remove_queue_entries` returns fewer than it was asked for. A short count means the list does not hold what memory named: a swallowed Redis error returns 0, and an expired or evicted `guild:{id}:queue` has nothing left to match. Divergence the bot creates itself never gets that far — an item a swap put on the deque is named by the entry `_listed` recorded for it, and every write that left the list short of memory sets `mirror_dirty`, which refuses the shortcut outright. The rebuild cannot be wrong by construction: it restates the whole list from memory.

**A swapped-in item keeps the entry the list holds until a rebuild.** `requeue_front()` may return a claim as a different object: the prefetch's `CancelledError` handler hands back a lazy search it had already resolved, and `_neutralize_prefetch` rebuilds a completed prefetch with the stream extraction's title, uploader, thumbnail and duration. `replace_item()` swaps any held slot, pending or claimed, for a re-minted copy. None of these serializes like the entry on the list. `GuildQueue._listed` records the replaced entry against the new object (keyed on the object, which hashes by identity), a second swap carries the first record over, and the record goes when the item leaves the deque or a rebuild that serialized it lands. `_mirror_entry()` is the serializer for the byte-exact writes that must match the list as it stands — the LREM and `_claimed_blobs()` — while a rebuild (`_write_mirror`'s, or the song start's over a stale mirror through `mirror_entries()` and `note_mirror_write()`) writes every live object's own serialization and drops the records of the objects it serialized, so a swapped-in item's fields reach Redis at the next rebuild rather than never. Both rebuild legs serialize before their await and drop after it, so a swap landing in that window keeps its record: the list holds the bytes it replaced. Without the record, removing a swapped head misses LREM and rebuilds the list, and a swapped head claimed again hides from `_claimed_blobs()`: with a byte-identical twin pending (one video listed twice in a playlist), the LREM takes the claimed copy's entry, the song start's LPOP then retires the next song's, and nothing marks the mirror dirty. A crash before a rebuild restores a swapped item in its listed form, which re-resolves or replays the same song; after one, in its live form.

Counted per distinct serialization, never `LREM … 0`: two enqueues of one song usually differ on the wire (`queue_position`, `queued_at`), but when they do not, removing "all matching" would take out a copy still queued.

**No residual window against a concurrent mutation**: the loop settles its claim through `commit_dequeue()`, the async context manager that holds the bulk mutex across the caller's own store dispatch, so the in-memory settle and the start transaction's server-side LPOP land under one hold. This closed the window a separate commit-then-dispatch used to leave open, where a bulk mutation scheduled in that event-loop tick raced the LPOP server-side. A caller with no Redis write to make passes an empty body.

The hold is bounded by `_START_WRITE_TIMEOUT` (5s, musicplayer.py). Without it a stalled Redis would park `-play`/`-clear`/`-shuffle`/`-remove` for that guild for the write's connect and socket timeouts, 5s each. The transaction runs under `send_once()` ([Redis connection retry](#redis-connection-retry)): redis-py runs the whole `MULTI/EXEC` through `call_with_retry`, and a re-sent one whose first reply was lost would LPOP twice. Cancellation is not retried, and redis-py disconnects the connection on `BaseException`, so nothing poisoned returns to the pool. The start transaction is the ONLY write under the hold: a second one through the same stalled pool would park the guild for the rest of the stall, which is what the bound exists to prevent.

**A start transaction that does not land leaves the list one entry ahead of memory, and the queue records that rather than repairing it in place.** `pop_queue_and_start_song` is `@_guild_op`-wrapped, so a Redis failure is swallowed and returns `False`; the timeout reaches the same conclusion, and so does a `vc.play()` that raises after the settle (the report is in a `finally`). In every case the in-memory settle already happened, so an LPOP at the next start would retire the wrong entry — replaying a song after a crash and recording it twice in `play_history`, forever. The loop tells the queue through `GuildQueue.note_mirror_write(landed, retired)`, and while `mirror_dirty` is set the next song start calls `rebuild_queue_and_start_song` — DEL + RPUSH from memory plus the state and snapshot HSETs in one MULTI — instead of the LPOP, so the song is parked over a correct list or nothing changed. Any `-clear`/`-shuffle`/`-remove` rebuild clears the flag in passing (the LREM shortcut is refused over a stale list, since LREM keeps whatever it does not name), and a further failure leaves it set. Cost under a persistently slow Redis is one bounded attempt per song start. A crash inside the window restores the song from its stale entry and replays it: a duplicate, never a loss — the state the list holds then is exactly what it held before the start, and restore already replays from it.

---

### Now Playing Host Model

While a song is live, the **Now Playing embed block** (`[now_playing, paused?, next_up?]`, built by `np_embed_block()`) lives in exactly one **host message** — the newest bot message in the player's channel — so the live progress bar is always at the bottom. Full design: [NOW_PLAYING_EMBED_ATTACH_PLAN.md](NOW_PLAYING_EMBED_ATTACH_PLAN.md).

Mechanics:

- **`MusicContext.send()`** (installed bot-wide via `get_context`): every command response in the player's channel, while a song is live, is sent as `NP block + response's own embeds` in **one message** (atomic — the bar is never even momentarily buried). After the send, `_adopt_np_host_if_current(message, own, song)` makes that message the new host and retires the old one. The adopt is gated on the song still being current — the send's `await` can cross a song boundary, and adopting a stale block would delete the next song's fresh host (the gate sheds the stale block from the just-sent message instead).
- **A `-play` whose song lands at the queue head answers with the block alone.** The block's `next_up` card and the `-play` confirmation share one renderer (`_queue_entry_description`), so for that entry they are the same card — the command re-hosts the live block via `repin_now_playing()` instead of sending a second copy. Dedicated, not a response host: a response host with no own embeds strip-edits to a blank message when it retires.
- **Retiring the old host**: a *dedicated* NP message (sent by `_send_now_playing` with nothing else) is deleted; a *command-response* host is strip-edited back to its own embeds. All mutations of an old host (progress-tick edits, retires) go through `_np_edit_lock` so a strip/delete is always the final write.
- **Pointer-first, synchronous adoption** (`_adopt_np_host`): the host pointer swap happens atomically on the event loop before any awaits, so no progress tick can edit a message that is about to be retired.
- **`send_with_np()`**: for bot-initiated messages (loop errors, notices) — same attach behavior outside a command context. **Never** send to the player's channel with a bare `channel.send()` while a song is live, unless it is a message an edit loop owns.
- **A message an edit loop owns is never the host**: `-ping`, `-debug`, the queue-progress card and the alone-disconnect countdown card. A host is re-rendered from its *cached* send-time own embeds on every progress tick, so hosting one that another writer keeps rewriting would undo that writer's frames once every `NOW_PLAYING_UPDATE_INTERVAL_SECS`. All four send plainly, carry no block, and leave the current host in place above them until something adopts a new one. The countdown pays that burial back when it ends on the staying path (`repin_now_playing()`); its leaving path retires the host inside `cleanup()` anyway. Listed with the delete-reason exception under [Now Playing host invariants](#now-playing-host-invariants).
- **Song end**: the loop releases the host (the finished bar stays behind as a historical record) and fires one final edit so the bar renders fully complete instead of frozen at the last tick.
- **Stop/cleanup**: `retire_np_host_on_stop()` disposes of the host after all tasks are cancelled.
- Discord's 10-embed cap is checked defensively at attach time (worst case here is 6: the three-embed block, a collection card, its unavailable-songs notice and a short-walk notice).

**Progress bar**: `_progress_updater` edits the host's NP embed every `GuildSettings.np_refresh_secs()`: the larger of the server's `np-refresh` and `NOW_PLAYING_UPDATE_INTERVAL_SECS` (default 3 s), read before each sleep, so a change lands after the tick in progress. A server can slow its bar but never speed it past the bot's value, because the channel's edit bucket is shared with everything else the bot sends and edits there; the write is refused below the bot's value, and a stored value the bot has since overtaken runs at the bot's value and shows as `bot minimum` on the card. Position comes from the audio itself: `YTDL.read()` counts frames (`elapsed_secs = frames × 20 ms`), and `position_secs = start_offset + elapsed_secs`. Because discord.py's `AudioPlayer` simply doesn't call `read()` while paused, the counter freezes automatically for explicit pauses **and** involuntary stalls (voice reconnects) with zero bookkeeping. `position_secs` is the single source of truth for every position surface (bar, presence tooltip, paused card).

**Identical re-renders are not pushed.** `_push_np_edit` compares the rendered payload
(`[e.to_dict() for e in embeds]`) and the host id against the last pair it sent
successfully, and returns without a PATCH when both match. While a song with a known
duration plays, the two never match: the bar prints the elapsed clock
(`fmt_duration(int(elapsed_secs))`), which changes every second, so at any cadence of 1 s
or more every tick is a real PATCH on the channel's bucket. That is why the cadence has a
1 s floor and why a server's `np-refresh` can only slow it. What the guard skips is a card
with nothing moving on it, such as a song with no duration, whose bar is empty. Keying on
the payload rather than on playback position covers pause state, next-up, volume and a
swapped-in own embed without enumerating them — the same approach `dashboard.py` uses for
`-ping` and `-debug`. The pair is recorded only after a successful edit, so a failure
cannot suppress its own retry, and `_release_np_host` clears it because retirement can
strip-edit the message by a path that never reaches `_push_np_edit`.

A guild with **debug mode** enabled changes the payload even then: the footer carries the
runtime snapshot, which `RuntimeSampler` resamples every `sample_interval_secs()`: the
bot's `now_playing_update_interval_secs()` floored at 1 s and capped at 5 s, re-read each
tick. That is the footer reporting live values; debug mode is opt-in per guild and off by
default.

**Presence**: `update_activity(song)` sets a "Listening to *title · uploader*" activity with `timestamps` derived from `position_secs` (backdated `start`, computed `end`). While paused, `timestamps` is empty — Discord's Activity schema has no "frozen" representation. On song end it resets to "Playing music", but only when **no other guild** is still playing.

---

### Queue rows

`src/queue_rows.py` renders one queued item as a row of text, and owns the ETA walk that runs down a listing. It is pure: no player, no queue, no Discord call. A listing reads the same wherever it appears because there is one formatter, and it has two callers: `-queue` (`MusicPlayer.queue_embed`, two-line rows) and the queued album and playlist cards (`MusicPlayer.queued_rows`, one-line rows). The single-entry "Up next" and "Queued song" cards are `MusicPlayer._queue_entry_description`, a separate renderer over the same display fields — a row is one line of a list, a card is a labelled block — so a change here reaches the listings but not those cards:

```
`index` [**title**](link) · `length` · Est. playing at **<t:1790000180:t>**
channel · @requester                                   (with a byline)
```

**Times are Discord timestamps.** Every ETA — a row's, a card's "Est. playing at" and the Now Playing "Estimated finish" — is sent as `<t:EPOCH:t>` by `discord_time`, which each reader's client renders as a clock time in their own zone and locale; the bot holds no zone. A moment a day or more out takes `:f`, which adds the date. Discord renders the tag only in a description or a field value, which is where every ETA sits.

`queue_rows` numbers rows from a `first_index`, chains the `EtaWalk` from the state its caller seeds (the playing song's remaining time, then every item ahead), and ends in `*... and N more*`. It is bounded twice: `ROW_LIMIT` rows, and `ROWS_BUDGET` characters, because ten rows at both caps pass an embed description's 4,096 on their own. Two-line rows are set apart by a blank line and one-line rows are not. An unknown length marks the walk uncertain, and every later time renders with a `~`.

**An unresolved search renders the same row.** A Spotify track is queued as a `QueueObject` carrying its `ytsearch:` term and only becomes a song when it is about to play, so the row cannot wait for yt-dlp. The four display fields the walk knows sit under the names a resolved song uses — `title`, `uploader` (the artists), `duration` and `webpage_url` (the Spotify track page) — and the formatter reads one set of attributes whether or not the item has resolved. They persist on its `SongQueueEntry`, so a track the walk named no row for restores as its search text and `resolving...`. The length is Spotify's and not the YouTube match's: `advance_walk` counts it and marks everything after it approximate, and `queue_runtime` adds it while keeping the total's `~`.

**What the rows cost.** The four display fields are stored per queued track, so a fully described collection track on `guild:{id}:queue` is ~540 bytes (measured; serializing one `_PUT_CHUNK` of 1,000 is ~2.1ms). The cached walk under `spotify:playlist:v5:{id}` / `spotify:album_tracks:v3:{id}` carries a `tracks` array beside `titles`, one `[name, artists, duration_secs, url]` row per title — which is what the key versions were bumped for, and roughly triples that value. A 10,000-track collection therefore holds ~2 MB of cache plus ~5 MB of queue mirror, against the 256 MB the bundled Redis is given; both keys carry a TTL, so they stay eviction candidates under `volatile-lru` (see the eviction rules). On a cache HIT the rows are rebuilt `_CACHE_ROWS_CHUNK` at a time with a loop yield between chunks: the rebuild is ~6ms for 10,000 rows and a hit takes neither the walk slot nor the single flight, so without the yield every caller paid it on one tick.

**A queued-collection card lists -queue's rows.** `queued_rows` runs after the put: it finds the first queued track in the display order by identity, walks the ETA to that slot and lists from there, so the card's numbers and times are the ones `-queue` shows for the same tracks. On the card every row would share one requester and mostly one artist, so it takes the one-line density, and its facts line drops "Est. playing at" because each row has its own. A YouTube playlist's tracks are resolved songs already, so its card gets links, lengths and times from the same call with no new data.

---

### Queue progress card

A collection enqueue that outlives its server's `queue-progress-delay` (`QUEUE_PROGRESS_DELAY_SECS` unless the server set its own, 2–60 s) gets a live card in the channel saying how far it has got (`src/queue_progress.py`). It is deleted the moment the request settles: when `place()` returns, before the confirmation is sent, or when `-stop`, `-clear`, `-remove` or a teardown drops the request.

**A drop is heard mid-resolve.** Those commands stamp `PlayRequest.dropped_by`, and `place()` reads the stamp only once the resolve returns — about 90 s after the stamp for a 5,547-track playlist. So the stamp also sets `PlayRequest.settled`, an `asyncio.Event` handed to the card and to the slow-resolve notice, and `retire_player` sets it for every unplaced request on the player it retires (a kick or the alone-watchdog calls no command). The message comes down at once; the resolve itself runs to completion and its result is discarded at `place()`, which is where the "dropped" reply is sent.

**So is the end of the placement.** `place()` sets the same event on its way out, placed, refused or stalled, so neither message waits for the command to return. Everything after the put is the reply, and its sends and reactions are Discord round trips that can outlast the delay: on a cold start a playlist queued in 1.7 s and Discord held the confirmation's 👍 reaction for 2.0 s, which is long enough for a card waiting on the return to come up at 2.5 s, under a confirmation already posted. The interjection route still retracts after the interrupt, because `interject()` runs inside `place()`'s body.

**The wait is in the resolve, not in the enqueue.** Measured on a YouTube Mix whose walk yielded 1,671 entries — 492 distinct videos, see [The playlist cache](#the-playlist-cache): 28.98 s of a 29.60 s command is `queue_source`, and the insert is 0.01 s. A bar counting songs added to the queue would sit at 0 for 29 seconds and then jump to 100 % in one frame, which is worse than no bar. So the card reports the resolve, and its numbers come from the source walking its own pages.

**Two phases, because the others are unreachable.** `FETCHING`, and `STALLED` once the card passes its ceiling. A "queued" or "done" render would exist for less than a frame — the insert is 0.01 s and the card is deleted immediately after — and every failure path deletes the card before anything could render one.

**Where the numbers come from.** A Spotify collection is easy: the pager reads `total` from page 1 and reports after every page, so its bar is determinate from the first tick. A YouTube collection has no such channel — `YTDL.yt_playlist` awaits one `extract_info` that returns after the whole continuation walk, so the track count and the tracks would arrive in the same tick, milliseconds before the card is deleted. It gets one built for it (see [Progress out of a yt-dlp worker](#progress-out-of-a-yt-dlp-worker)). A collection with no header count at all — a Mix (`RD…`, other than a curated `RDCLAK5uy_` list), a channel tab — still renders indeterminate: an elapsed line rounded to 5 s and no bar. That is a steady state, not a transient one.

**`total` and `done` are allowed to disagree at the end.** For Spotify the numerator counts playlist ITEMS walked, and the list queued omits removed tracks and nameless episodes; a local file carries a name and is kept. For YouTube the denominator is the playlist header's count, while `_playlist_tracks` drops null, ID-less and id-only (private or deleted) entries after extraction, so a playlist with deleted videos finishes at 1668/1671 and never fills. The card is deleted 0.01 s later either way; what the user is told they queued comes from the confirmation, not from here.

**The card is a SECOND message and never becomes the confirmation.** `play_pipeline._reply` sends the confirmation through `MusicContext.send`, which prepends the Now Playing block and adopts that message as the NP host. A card sent with `ctx.channel.send` — which it must be, or the progress updater rewrites it every 3 s — can never do that, so merging the two would stop every playlist enqueue from re-hosting the NP card at the channel bottom. The cost of not merging is that the existing host sits *above* the card, edited invisibly, for the card's whole life: one of the documented exceptions to the host model, listed under [Now Playing host invariants](#now-playing-host-invariants), bounded by the delete, and NOT by the ceiling below — that stops the card EDITING, it does not take it down, so a resolve that outlives it leaves the host buried until the enqueue finally settles.

**Two entry points.** `commands/play.py::_resolve_and_place` covers `-play`, `-playnext` and the cold start; `play_pipeline.interject_flow` covers `-playnow <playlist>` and plain `-play <playlist>` over a paused song, which return one level above `_resolve_and_place` and would otherwise get nothing. Only the first has a playback gate hold, so only the first is subject to the ordering rule below.

**Ordering, at the first entry point.** The card is entered on the outer `AsyncExitStack` **before** the gate hold, so LIFO unwinds it after: taking the card back awaits a Discord call, and on a cold start no await may sit between `abandon_cold_start`'s hold-count read and the hold's release, or two participants each read the other's hold and neither tears the player down.

**The driver is stopped by a signal and awaited, never cancelled.** The send is deferred past the delay, so it is owned by a task — the command body is blocked inside `queue_source` and cannot wait it out. That task both sends and then edits, so there is a recurring window in which the message exists on Discord and the local handle does not; cancelling inside it orphans the card permanently, because the teardown reads `None` and deletes nothing while the POST lands anyway. So the task that sent the card deletes it in its own `finally`, and the teardown sets the settled signal and joins the task, bounded by `QUEUE_PROGRESS_JOIN_SECS`. The delete suppresses `HTTPException` — it runs while an `ExtractionError` may be propagating, and a 404 about a card the user deleted must not replace the real error.

**Nothing edits under the place lock.** `PlayRegistry.place()`'s body is the put alone, bounded by `PLACE_TIMEOUT_SECS`; the card's state object takes a plain attribute store and the driver renders on its own cadence.

**The edit budget is per channel.** Discord allows 5 edits / 5 s per channel and every `PATCH /channels/{cid}/messages/{mid}` there shares one bucket, which the NP progress bar already spends a third of at its 3 s cadence. A 429 never reaches `safe_edit` — `HTTPClient.request` logs it and sleeps the bucket internally — so the symptom is the NP bar silently freezing, invisible in our logs. Three things keep the card inside the budget:

- `QUEUE_PROGRESS_TICK_SECS` defaults to **5.0 s** with its own floor of 2.0 s, not the dashboards' 0.05 s: `-ping` and `-debug` can share that floor because their deadlines cap the damage at ~8 edits, and this card has no such cap. `-settings bot queue-progress-tick` goes no lower than 3 s, so the card and the NP bar at their fastest chat cadences are 0.67 edits/s.
- **One card per channel.** `PLAY_INFLIGHT_MAX` is 16 and requests resolve concurrently, so a pasted burst would otherwise arm sixteen edit loops on one bucket. `PLAY_RESOLVE_CONCURRENCY` cannot throttle them — it is taken inside `_extract_once`, below where the card is entered, so requests 3..16 park there and are *guaranteed* to cross the display threshold. The claim is taken when a card is about to be sent rather than at entry, so a cache hit that finished inside the delay never denies the slot to a slow sibling. A request that loses it asks again every tick, so its card appears once the other is taken back rather than never. The span records `play.progress_card` (`shown`, `claimed_elsewhere`, `stalled`, `send_failed`), and a stall also logs a WARNING with the counts it reached.
- **The count is quantized to the bar's cells.** The bar is the Now Playing bar (`util.progress_line`), labelled `` `done` … `total` songs `` where the NP card puts clock times. A Spotify page landing every ~300 ms moves the raw count six times per tick, so `embeds_changed` would suppress nothing. The number rendered is the smallest count that fills the cells the bar draws, so the two never disagree and a whole enqueue costs at most `BAR_WIDTH` edits. This is also why a determinate card shows no elapsed line: the elapsed step moves every tick by construction, which would undo the quantization and put the card back to one edit per tick.

**What the card does NOT fix is the composite.** Card + NP bar is 0.2/s + 0.333/s, comfortably inside the 1.0/s the bucket allows. Add a `-debug` at its 1 s tick and the channel is at **1.533/s — 7.67 edits per 5 s against 5**, for the dashboard's whole 8 s deadline. That overlap is already 33 % over budget on `main` without the card, so the card worsens an existing problem rather than creating one; the honest statement is that the per-feature budgets hold and the composite does not, and the thing that gives way is the NP bar, silently. Anyone adding a fifth edit loop to a channel should fix the composite rather than size against the remainder.

**The card owns its own deadline.** Nothing else bounds the work it watches: `PLAY_RESOLVE_WAIT_SECS` bounds the wait for a resolve slot and deliberately not the extraction inside it, `PLACE_TIMEOUT_SECS` bounds 0.01 s of a 29 s command, and yt-dlp's own `socket_timeout` × `retries` lets a single page hold 300 s with no aggregate bound across 56 of them. Past its ceiling the card renders its terminal state once and stops editing; the exit stack still deletes it when the enqueue finally settles. The ceiling is `card_ceiling(delay, tick, max)`: `QUEUE_PROGRESS_MAX_SECS`, or the delay plus two ticks if that is longer. The card sends after its delay and checks the ceiling only after each tick, so a shorter ceiling stalls it at its first check without one ordinary edit. All three are bot settings, read once as the card is entered, and `-settings bot` moves them separately; its write bounds keep a chat change clear of the rule (a max of at least the longest delay a server can set plus two ticks, and a tick that fits twice between them), and the per-card rule covers what the environment sets and what a reset or a start's stored values leave, which apply without write bounds. Each write bound is rounded inward to a value the grammar can type, and one that leaves no room makes the card and the refusal say which setting has to move first.

**The typing indicator keeps running under it.** `background_typing` is refcounted per channel, so suppressing it for a collection would drop it for every other `-play` in flight there.

---

### Pause / Resume

`-pause` / `-resume` funnel through single entry points on `MusicPlayer` so no call site can forget a side effect:

```
pause(vc):  vc.pause()  → store.heartbeat(pos, t)
                        → store.on_pause(t)          → _fire_pause_state_updates()
resume(vc): vc.resume() → store.on_resume(now)       → _fire_pause_state_updates()
```

- **The exact pause point**: `pause()` records the position itself because the ticker skips paused songs (frames are frozen, so it would rewrite one value for the whole pause). Both writes take the same `t`, so the legacy math below cannot count the gap between them as playback. Skipped when nothing is playing — `-pause` is reachable with no song.
- **Redis epoch accounting** (crash-recovery correctness): `on_pause` writes `pause_start_epoch`; `on_resume` folds the pause interval into `total_pause_seconds` and clears `pause_start_epoch`. Recovery position is read from `last_position_secs`, recorded by the heartbeat while the song played — no clock is consulted, so downtime is never credited. The epoch accounting above feeds only `_legacy_wall_clock_position_at`, the fallback for a hash written before the heartbeat existed, and goes with it one release after this ships.
- **`_fire_pause_state_updates()`** is a debounced one-off NP-embed edit + presence refresh, so the bar and tooltip freeze/unfreeze promptly rather than waiting for the next 3 s tick.
- `-pause` replies with the **block itself**, re-pinned (`repin_now_playing()`): the paused card (`_build_paused_embed`) is the block's second embed, built from live client state, so it appears under the song it describes and is gone the moment `-resume` rebuilds the block — nothing deletes it. It shows the frozen position, who paused and when (a Discord timestamp, so each viewer reads their own clock), and points at `-resume`. `-resume` calls `rehost_np_after_resume()` so a response that was hosting the block does not keep a live, advancing bar beneath whatever it said. `-pause` with nothing to pause answers too, separating an already-paused song from no song at all.

---

### Auto-Disconnect

Two independent triggers, the playback loop's (`musicplayer.py`) and `VoiceWatchdog`'s (`recovery.py`):

1. **Queue idle timeout**: `loop()`'s `queue_get()` times out after the server's `idle-timeout` with nothing queued → `stop()` → cleanup + disconnect. The setting is 5:00 by default and at most 30:00, and is read from `GuildSettings`' cache once per wait. Its minimum is the fixed wait it replaced, because the timer does not consult `PlayRegistry`: a shorter one could end the session while a `-play` is still resolving. Once `queue_get()` hands over an entry, the timer is rescheduled to `_IN_BAND_RESOLVE_TIMEOUT_SECS` (300 s) for that entry's resolve, so a wedged resolve cannot hold a guild with songs queued silent for the length of a long wait.
2. **Alone in channel** (`on_voice_state_update`):
   - Bot ejected (`before.channel` set, `after.channel` None) → full `cleanup()`.
   - Bot *moved* between channels → cancel any stale alone-timer from the old channel.
   - Last human leaves the bot's channel → start a countdown of the server's **`alone-timeout`** (`VoiceWatchdog._countdown`, tracked in `_timers`): sends a notice via `send_with_np` quoting the wait through `fmt_duration`, sleeps it, re-checks channel membership, and cleans up if still alone. The setting is 0:10 by default and at most 2:00, read from `GuildSettings`' cache once, when the countdown starts, so the notice, the sleep and both log lines quote one number. The cap is there because nothing pauses while the bot waits alone: the song plays on, the loop records it to history, and the queue keeps advancing. A human rejoining (or an explicit stop) cancels the timer. Any other channel change that leaves the bot alone, another bot joining or leaving included, restarts it: the replacement is stored before the old countdown unwinds, and a countdown removes only its own entry, so a later rejoin still cancels the replacement. Mute/deafen events (channel unchanged) are ignored.

`cleanup()` also cancels any pending alone-timer first, so the timer can't fire after cleanup and attempt a second teardown.

---

### Crash Recovery

On `on_ready` (cold start or session loss — **not** WebSocket resume, which fires `on_resumed`), `MusicBot._recover_after_ready` runs one settings hydrate pass, then spawns a `_restore_guild` task per guild (skipped if the guild already has a player). After the first `on_ready` of a process, once those tasks return, it runs the orphan config sweep ([Settings resolution](#settings-resolution)):

```mermaid
sequenceDiagram
    participant MusicBot
    participant Redis as GuildRedisStore
    participant VC as Discord Voice
    participant MP as MusicPlayer

    MusicBot->>Redis: acquire_recovery_lock() [SET NX EX 60, random token]
    Note over Redis: lock:guild:{id}:recovery — prevents two instances racing
    MusicBot->>Redis: get_recovery_gate() [pipelined: state hash + LLEN queue]
    Note over MusicBot: gate is None (Redis read failed) → skip with warning,<br/>retried on next on_ready. Queue *contents* deliberately not read here.
    MusicBot->>MusicBot: gate: voice/text channel IDs present?
    MusicBot->>MusicBot: channels still exist? if deleted → clear_connection() +<br/>notice to a usable channel
    MusicBot->>MusicBot: gate: anything restorable? (queue length or crashed song)
    MusicBot->>VC: voice_channel.connect(timeout=30.0, reconnect=True)
    MusicBot->>MP: MusicPlayer(...) + start() → loop() + _restore_state()

    MP->>Redis: get_playback_snapshot() — one round-trip for state +<br/>queue + now_playing + history
    MP->>MP: GuildSettings.seed(snapshot.config) → restore volume/loudness<br/>(only accepted fields; a legacy volume migrates via a SEED write)
    MP->>MP: crashed song → SongQueueEntry.from_crashed_state()<br/>→ queue.restore_crashed() (persisted=False)
    MP->>Redis: clear current_song immediately (at-most-once)
    MP->>MP: queue.restore_entries(pending) + history.restore()
    MP->>Redis: refresh_ttl()
    MP->>MP: _restore_complete.set() → loop() may dequeue

    MusicBot->>Redis: release_recovery_lock()
```

Key properties:

- **Lightweight gate**: `get_recovery_gate()` reads only the state hash and the queue **length** (LLEN). A `-stop`ped guild keeps its (possibly long) queue list, so gating on LLEN keeps that payload off the wire on every `on_ready`. The full payload is read once by `_restore_state` after a successful connect.
- **At-most-once crashed song**: `current_song` is written when a song starts and cleared when it stops ([The parked song](#the-parked-song)). On recovery the crashed song is rebuilt, injected in-memory only (`persisted=False` — it was never on the Redis queue list), and `current_song` is cleared immediately, even when the requester is unresolvable.
- **Failure isolation**: a failed snapshot read aborts the whole restore rather than fabricating partial state; the lock's 60 s TTL auto-expires if the holder crashes, and release compare-and-deletes so an expired holder cannot delete its successor's lock.
- **Intentional stop vs crash**: `cleanup()` calls `clear_connection()`, which empties the channel-ID fields — `on_ready` then skips that guild.

#### The parked song

`guild:{id}:state` holds the song that is playing as **one `SongQueueEntry` blob** under
`current_song` — the shape its queue entry had before the start transaction LPOPed it —
and that blob is the whole record. `GuildStateData.current_song` is the one attribute
readers use, built by `_parked_song`:

- **It goes when the song stops.** A restart re-queues whatever is parked, so a park
  that outlives its song plays that song again. Once the song the loop waits on in
  `play_next.wait()` ends, the loop deletes the park before its first wait on anything
  outside the process (the next song's prefetch is one); `interject` deletes it in the
  MULTI that pushes the resume tail. A stream that failed and will be retried keeps it
  through the prefetch's neutralize, so a crash there retries the song. A song that
  ends on its own before the loop reaches that wait (while its Now Playing card posts)
  stays parked until the loop gets there.
- **A command that stops the song deletes the park first.** The loop deletes it only
  after the song's `after` runs, and a restart in between would re-queue a song the
  user skipped. `-skip`, `-jump` and `-restart` call `unpark_live` while the song is
  still live, then stop it: one attempt (`send_once()`), bounded at 1 s, past which the
  stop goes ahead and the park waits for the loop. A delete that lands before the song's
  start transaction is undone by it, so a stop in that window stays parked like the case
  above. `-restart` judges its verdict again after the unpark: one that changed in
  between (a `-clear` or `-play --next` moved the copy) leaves the song playing unparked,
  so a crash before it ends drops its rest, and the restart copy, if still queued, plays
  it from the top.
- **The blob is the parked song.** Present and readable, it is the entry; absent,
  `current_song is None` and `has_crashed_song` reads that. One that does not read is no
  parked song either: that song is not recovered, the rest of the hash still is, and the
  warning names the guild.
- **Thirteen `current_song_*` fields are scrubbed, and neither read nor written.** Builds
  from 2.53.3 through 2.59.2 spelled the song a second time under them, and builds before
  2.53.3 spelled it only there (`_RETIRED_SONG_FIELDS`). Every start transaction and both
  clear paths HDEL them beside the blob. Left behind in a hash one of those builds parked
  a song in, they outlive that song, and a rollback to such a build recovers it in place
  of whatever is playing.
- **A rollback past 2.60.0 does not resume the playing song.** Every earlier build reads
  `current_song_url` first and takes its absence for nothing parked, so the song playing
  when the rollback restarts the bot is dropped and the queue behind it plays on. The
  hash keeps the blob until that build starts its next song over it.
- **The floor for an upgrade is 2.53.3.** A build before it neither writes the blob nor
  clears one: coming straight from it, the song playing across the deploy is not resumed,
  and a blob it inherited from an earlier run of a newer build is read as the parked song.
- **The blob promotes the state hash to `hashtable`, and the encoding never comes back.**
  A parked entry is longer than `hash-max-listpack-value` (64 by default; the fully
  populated entry `TestTheParkedSongBlob` parks is a 430 B blob), so the first song start
  converts a hash that idles as a 104 B `listpack` on `redis:7-alpine`, and
  `clear_song_end_state` HDELing the blob does not convert it back: a guild that has ever
  played keeps a `hashtable` until the key expires. Never predict the sizes
  arithmetically, and always ask for `MEMORY USAGE … SAMPLES 0`: by default it estimates
  a `hashtable` from five sampled fields, which moved one at-play figure between 1,680 B
  and 3,472 B over five runs of the same test. See the stream-entry note below, and
  `TestTheParkedSongBlob` in the redis tier, which pins the promotion and the missing
  demotion and prints the idle, at-play and ended sizes under `just test-redis -s`.

`from_crashed_state` is then `replace(state.current_song, ts=position, persisted=False)` —
the entry, at the resume offset, with the LPOP already committed. `ts` is set there
unconditionally, so a blob's own offset never reaches playback; the recovered position
does. The entry is a resume (`is_resume`) when that position is past the blob's own `ts`,
where the song started: the song was heard, so it is announced as resuming, its rows
read "resumes at", and like an interjection's tail it records its play even if its
stream then fails, since the crashed process never recorded it. A crash before the first
heartbeat leaves the position at the start, and the song comes back as a plain start. The entry carries the `thumbnail`, so a recovered head's queue row keeps its cover,
and the card's ids, which reach two places: `_dispose_previous_np_card`, which deletes a
card by them, and
`play_history.message_id`/`channel_id` when `_flush_played` archives a head a removal
destroys. The delete is gated on the card's `dedicated` and a same-guild channel, and the card it
names was already gone when the tail started, so it is a wasted DELETE at worst.

---

### Graceful Shutdown

Triggered by `-stop`, the alone-timer, bot ejection, or container shutdown:

```mermaid
sequenceDiagram
    participant Trigger as Trigger (-stop / alone timer / eject)
    participant MusicBot
    participant MP as MusicPlayer
    participant Redis as GuildRedisStore
    participant VC as Discord VoiceClient

    Trigger->>MusicBot: cleanup(guild)
    MusicBot->>MusicBot: cancel alone-timer; atomic mps.pop(guild.id)
    Note over MusicBot: pop-first gate — a concurrent cleanup call gets None and returns
    MusicBot->>MusicBot: cancel_join(guild.id) — awaited alone, on cleanup's own task
    Note over MusicBot: it is the one task that can put the bot back<br/>in the channel after the disconnect below
    MusicBot->>MP: gather-cancel: _prefetch_task, _progress_task, _heartbeat_task,<br/>_pause_debounce_task, _player, _restore_task
    Note over MusicBot: all settle before the disconnect; one that raises<br/>is logged and the teardown carries on
    MusicBot->>MP: retire_np_host_on_stop()
    Note over MP: no task can race this; dedicated NP msg deleted,<br/>command-response host strip-edited
    MusicBot->>VC: leave_voice(voice_client, force=bot still in a channel?)
    Note over VC: forced only when there is a voice state to clear,<br/>its confirmation wait capped — see Voice teardown below
    MusicBot->>Redis: store.clear_connection() + refresh_ttl()
```

`clear_connection()` distinguishes intentional stop from a crash (the Redis queue list is intentionally left intact — only the channel IDs and now-playing state are cleared). On process shutdown, `MusicBotApp.close()` tears down the archive tier, the Redis pool, the yt-dlp pool, the chart pool, the two long-lived HTTP sessions and the span flush, in that order — the step list lives in `.claude/rules/lifecycle.md`, beside the code that owns it, rather than twice. The drainer's leg is the one worth naming here: it cancels, then makes one bounded final-drain attempt so a healthy Postgres receives whatever is buffered, and never raises, even for an already-crashed task. Every step is guarded individually, so no failure can skip a later one. Anything left in the outbox simply drains on next start.

---

## Data Model

### In-Memory Structures (per MusicPlayer instance)

`MusicPlayer` uses `__slots__`. Key attributes:

| Attribute | Type | Description |
|---|---|---|
| `current_song` | `Optional[YTDL]` | The `FFmpegOpusAudio` object currently playing |
| `play_next` | `asyncio.Event` | Set by the `after=` callback (thread-safe via `call_soon_threadsafe`); cleared at the start of each loop iteration |
| `queue` | `GuildQueue` | All queue state and operations (one deque + cursor, private to the class) |
| `history` | `GuildHistory` | Played songs: the in-memory ring (maxlen 50) and the Redis list are what `recent()` reads — it never touches Postgres. That list carries **no TTL, ever** (PERSISTed, capped by LENGTH); Postgres `play_history` is the durable record behind it, fed by the outbox drain and read only by `-leaderboard` |
| `play_message` | `Optional[discord.Embed]` | Cached NP embed for `-now`; cleared on song end |
| `volume` | `float` | 0.0–1.0; applied via FFmpeg `-filter:a volume=` on next song |
| `store` | `Optional[GuildRedisStore]` | `None` if no Redis configured |
| `_player` | `Optional[asyncio.Task]` | Long-lived `loop()` task |
| `_prefetch_task` | `Optional[asyncio.Task]` | Active `_prefetch_next_song()` task |
| `_prefetched_head` | `Optional[tuple[QueueObject, QueueObject]]` | The entry the prefetch claimed and what it resolved to, for the cards (matched by identity) |
| `_restore_task` / `_restore_complete` | `Optional[asyncio.Task]` / `asyncio.Event` | One-shot `_restore_state()`; the event gates `loop()`'s first dequeue |
| `_progress_task` | `Optional[asyncio.Task]` | Per-song progress-bar updater |
| `_heartbeat_task` | `Optional[asyncio.Task]` | Per-song position recorder for crash recovery; started only when a store exists |
| `_pause_debounce_task` | `Optional[asyncio.Task]` | Debounced pause/resume embed+presence refresh |
| `_skip_history_for` | `Optional[YTDL]` | Set by `interject()` to the parked song whose history add is deferred to its resume tail (holds identity, not a flag — the song can end during interject's awaits) |
| `_np_host_message` / `_np_host_own_embeds` / `_np_host_dedicated` | host pointer + its own embeds + kind | The one message currently carrying the NP block |
| `_np_edit_lock` | `asyncio.Lock` | Serializes old-host mutations (ticks vs retire) |
| `_background_tasks` | `set` | Keeps fire-and-forget tasks alive (GC guard) |

### Redis Schema

**The schema is defined in one place: `src/guild_state.py`** — field constants + frozen value objects with `from_redis`/`to_redis` converters; no other module touches raw wire bytes. Wire formats are pinned by golden-fixture tests (rolling restarts mix writers, so serializer changes must keep old entries readable).

All guild keys are prefixed `guild:{guild_id}:`. `GUILD_TTL = 86400` (24 h idle expiry), refreshed on writes, restore, and clean shutdown. Every song start re-arms the queue key after its LPOP, since a guild playing a long queue writes nothing else to it while the heartbeat keeps the state key alive; a lapsed list would leave recovery the playing song alone, and a later RPUSH onto the empty key would be LPOPed by the next start. The heartbeat task re-arms all three keys once per hour of playback, for a single song longer than `GUILD_TTL`.

| Key | Type | Schema | TTL |
|---|---|---|---|
| `guild:{id}:state` | Hash | 9 fields → `GuildStateData`: `volume`, `voice_channel_id`, `text_channel_id`, `current_song` (the parked `SongQueueEntry` whole — [The parked song](#the-parked-song)), `last_position_secs`, `last_heartbeat_epoch`, `play_start_epoch`, `total_pause_seconds`, `pause_start_epoch` | 24 h |
| `guild:{id}:now_playing` | Hash | 12 display fields → `NowPlayingData`: `title`, `webpage_url`, `uploader`, `duration`, `thumbnail`, `view_count`, `like_count`, `abr`, `asr`, `acodec`, `requester_id`, `requester_mention` | 24 h |
| `guild:{id}:queue` | List | JSON entries discriminated by `"type"`: `"qobj"` → `SongQueueEntry` (`webpage_url`, `title`, `requester_id`, `ts`, `user_input`, `duration`, `uploader`, `thumbnail`, `persisted`, `interjected`, `is_resume`, `start_paused`, `queued_at`, `queue_position`, `query_source`, `played_at`, `np_message_id`, `np_channel_id`, `np_dedicated`, `ytsearch` only while the item has not resolved, and `resolved_term` / `resolved_isrc` / `resolved_secs` only on a resolved Spotify item — the search it came from, for [the age rescue](#an-age-restricted-top-hit)). An entry whose `"type"` is not `"qobj"`, or missing `webpage_url`, `title` or `requester_id`, is dropped as corrupt. RPUSH on enqueue (LPUSH to the front for interjection resume entries); LPOP inside the atomic start transaction | 24 h |
| `guild:{id}:history` | List | JSON `HistoryEntry` objects (most recently RECORDED first), LTRIMmed to `HISTORY_CACHE_LIMIT` (50) and PERSISTed on every push. The **only** source `-history` reads, in both archive modes | **none, ever** |
| `bot:{application_id}:config` | Hash | One field per `-settings bot` knob, named as its env var in lower case (`Knob.field`); absent runs the knob on its environment value. Written only by `BotSettings.write`/`write_reset`, applied at startup by `BotSettings.hydrate`, skipped while `BOT_SETTINGS_OVERRIDES=ignore`. One per application, so bots sharing a Redis cannot retune each other; `debug-default` is never stored | **none, ever** |
| `guild:{id}:config` | Hash | 8 fields → `GuildConfig`, a guild's DURABLE choices: `debug_mode` (`"1"`/`"0"`), `volume`, `loudness` (`off`/`peak`/`normalize`, resolved by `GuildConfig.loudness_mode()` at read time, which reads a mode it does not know as unset), `idle_timeout_secs`, `alone_timeout_secs`, `np_refresh_secs`, `slow_notice_secs` (`0.0` is off), `queue_progress_delay_secs`. Every field is `Optional` and **absent means "no choice made"** — distinct from an explicit `0`/`false`, which is why it cannot be a plain `bool`. Deliberately NOT fields on `:state`: that hash expires in 24 h, so a choice stored there reverts on any guild idle for a day. A numeric value outside `CONFIG_DOMAIN` reads as unset. Beside the settings, `writer_app_id` records the application that last wrote one (not a setting; reads ignore it). A field in `RETIRED_CONFIG_FIELDS` (`timezone`) belongs to a removed setting: reads ignore it and every config write deletes it. Written only by an explicit command, PERSISTed, deleted on `on_guild_remove` and by the startup orphan sweep ([Settings resolution](#settings-resolution)) | **none, ever** |
| `history:outbox` | Stream | Global (all guilds) write-ahead buffer for the Postgres archive, drained by the `drainers` consumer group — same `HistoryEntry` wire bytes under field `e`, each carrying `guild_id`. Near-empty in steady state; grows only while Postgres is down. Written only while `HISTORY_ARCHIVE_ENABLED` is true | **None — deliberately persistent** (holds not-yet-durable entries; never an eviction candidate under `volatile-lru`) |
| `leaderboard:v{n}:{guild_id}:{days}:{top_n}` | String | JSON aggregate cache for `-leaderboard` — one entry per requested window (`:0` = all-time). TTL'd, so it is a legitimate `volatile-lru` eviction candidate: losing it costs one re-query | 60 s |
| `analytics:agg:v{n}:{guild_id}:{days}` | String | JSON aggregate for `-analytics`, one entry per allowlisted window. The authoritative half: every text field on the card is built from it, so a PNG hit with this evicted still runs the SQL | to the next UTC midnight |
| `analytics:png:v{n}:{guild_id}:{days}:{digest}` | Bytes | the rendered chart, keyed by a digest of the aggregate it was drawn from so a stale entry MISSES rather than pairing an old chart with fresh numbers. Raw bytes, not JSON, which cannot carry them | to the next UTC midnight |
| `lock:guild:{id}:recovery` | String | random token (SET NX EX — one restore per guild) | 60 s |
| `ytdl:loudness:v1:{webpage_url}` | String | `{i, peak}` — one song's integrated loudness and SAMPLE peak, in LUFS and dBFS, written only by a server running `loudness normalize`. `{unmeasured: true}` instead when the scan produced no level. Evictable: losing it costs one re-scan ([Loudness normalization](#loudness-normalization)) | 30 days; 1 hour for `unmeasured` |
| `ytdl:stream:{webpage_url}` | String | JSON dict stripped to `_STREAM_CACHE_FIELDS`: identity and display (`url`, `webpage_url`, `title`, `uploader`, `uploader_url`, `upload_date`, `thumbnail`, `description`, `duration`, `tags`, `view_count`, `like_count`, `dislike_count`), audio shape (`abr`, `asr`, `acodec`), serve attribution (`format_id`, `protocol`, `vcodec`), and `audio_candidates` — the mined fallback ladder, 1.28 KB/rung measured, taking an entry from 4.66 KB to 8.49 KB of payload and 5.22 KB to 10.34 KB resident (it crosses jemalloc's 8192 size class) | `expire − now − 1800s`; not written if < 60 s |
| `ytdl:source:{normalized search}` | String | `(webpage_url, title)` resolution of a search query | 24 h |
| `shortlink:v1:{host}/{code}` | String | JSON `{"target": <link>}` for a resolved [short link](#short-links), or `{"target": null}` for a dead one. A failed resolve is never written. TTL'd, so eviction-safe | 24 h resolved, 1 h dead |
| `spotify:track:{id}` | String | `"Title Artist"` search string | 24 h |
| `spotify:playlist:v5:{id}` | String | JSON object: `titles` (the kept tracks' search strings), `tracks` (one `[name, artists, duration_secs, url]` display row per title, index-aligned with `titles`), `name`, `duration_secs`, `duration_partial`, `unavailable`. Written only by a complete walk | 1 h (user-editable) |
| `spotify:album_tracks:v3:{id}` | String | The playlist object's shape, `tracks` included, plus `artists` and `thumbnail`. Written only by a non-empty walk that counted exactly the album's `total` | 24 h |
| Spotify token | String | Access token cached with its remaining TTL | token expiry |

### Postgres Schema

Applied by the in-app migration runner (`src/db_migrate.py`; files in `migrations/`, `schema_migrations` ledger, `pg_advisory_xact_lock` around each run):

- **`play_history`** — one row per played song: `id` (identity PK), `guild_id`, `title`, `webpage_url`, `duration_secs`, `played_secs`, `requester_id`, `requester_name`, `thumbnail`, `uploader`, `played_at timestamptz` (when the audio started — stamped once per play, so an interrupted song files under the moment it first began, not the moment its resume tail ended), `inserted_at timestamptz` (server default; not on the wire), `message_id` and `channel_id` (the NP host at song end and the channel it was in — resolvable only as a pair, via `channel.get_partial_message(message_id)`, and both captured off the same message so they are both real or both `0`. They identify the host and do not promise it still exists: a dedicated card the bot retires is deleted after its id is recorded — at a `-restart`, a teardown, a stream that never opened, and a parked tail leaving the queue by `-clear`, by `-remove`, or by a dequeue that failed before it could play. A reader that fetches the message must expect a 404), `queued_at timestamptz` (read at **ask** time — when the user's command message was sent) and `queue_position` (read at the **insert** — how many songs were ahead of it when it took its slot, counting the one playing; 0 = played immediately, and also what a row predating the fields carries. Rows written before the insert-time mint carry the dispatch-time depth, which differs only when two requests resolved together. `queued_at` comes from the message snowflake, so it counts the 1–4s yt-dlp resolve and gateway delivery as the wait they are — but it is Discord's clock while `played_at` is the host's, so under host drift `played_at − queued_at` can come out slightly negative: that is skew, not corruption.), and `query_source` (how the song was asked for: the literal `search`, or the host of the pasted link — `''` = unknown). **No NULLs** — the wire format's zero-value convention carries over (epoch-0 `played_at`/`queued_at` = unknown), because NULLs would break dedup-index semantics. Named `CHECK` constraints are the schema lock, held up by `HistoryEntry.__post_init__` clamping every value into the column domain before an insert is attempted.
- **`play_history_dedup`** — unique on `(guild_id, played_at, webpage_url)`: the at-least-once drain's dedup key. Uniqueness only; `play_history_recent` `(guild_id, played_at DESC, id DESC)` serves the reads. It bounds row *selection* for both `-leaderboard` aggregates via its `guild_id` prefix, and their `LATERAL` legs seek on it directly; it cannot bound the aggregation itself, which visits every matching row for that guild by definition.
- **`play_history_rejected`** — rows the server refused, payload preserved verbatim as `bytea`. Expected to stay empty but for a link too long to index (past about 2,700 bytes); inspect with `just db-rejects`.

#### Why `query_source` is stored rather than derived

`webpage_url` looks like it already encodes where a request came from, and for link-shaped input it does — a SoundCloud link archives with a `soundcloud.com` URL, and any host `sources.py` does not special-case goes straight to yt-dlp and keeps its own. It collapses **three** kinds of request, though, and they are the three an operator most wants to tell apart:

- A **Spotify** link resolves to a *title string* (`queue_source` calls `Spotify.track`), which `yt_source` runs as a `ytsearch:`. The archived URL is yt-dlp's YouTube result.
- A **plaintext search** reaches `yt_source` the same way and is byte-identical once archived.
- A **pasted YouTube link** produces the same shape again.

Measured against a real archive after a smoke test: 11 Spotify `-play` invocations, 10 rows, every one hosted at `www.youtube.com`. So the classification is captured at parse time in `sources.py` and carried on the queue entry — which is also why a Spotify **playlist** track, which sits in Redis as an unresolved search and becomes a YouTube URL only at dequeue, still records Spotify.

One token, no dataclass per site: a constant for each special-cased service (`youtu.be` collapses onto `youtube.com` — a shortener is not a different service) and the bare host for everything else, which is what distinguishes `tiktok.com` from `vimeo.com` without a type apiece. `HistoryEntry.__post_init__` clamps anything outside `^[a-z0-9.-]{0,64}$` to the unknown sentinel, so `play_history`'s `CHECK` on the same domain can never fire — unlike `title` and `uploader`, this column holds only machine-minted values, so an out-of-domain one is a producer defect rather than an unusual song.

`-leaderboard` resolves it through the same `CROSS JOIN LATERAL` that picks each winner's title, so it means "how it was most recently asked for" and costs no extra planner work.

**Wire cost is a step, not a size.** Outbox entries pack into listpack nodes bounded by `stream-node-max-bytes` (4096), so resident memory per entry jumps whenever a node loses one entry rather than tracking the payload. Measured on `redis:7-alpine` over 50 000 entries, that cliff sits at ~440 B of payload: 486.8 B/entry below it, 547.4 B above. Adding this field crossed it, so the 256 MB compose Redis now holds ~491k un-drained plays instead of ~552k — an 11% cut in Postgres-outage runway bought with 18 wire bytes, and the empty token pays it just as fully as a populated one.

**The next boundary was the allocator's, not the node's.** Adding `channel_id` (~32 B populated) took a 484 B entry to 516 B and cost another 14%: 547.7 → 625.3 B/entry, 490k un-drained plays down to 429k. The node cap explains that one — 8 entries per listpack became 7 — but not the shape of the curve, which is **not monotonic in payload size**. An *unstamped* entry (`channel_id: 0`, 499 B) is the worst of the three at **678.3 B/entry**, worse than the larger stamped one, because 499 B still packs ~8 per node and pushes the listpack from 3872 B to 3977 B — over 4096 with its header, into jemalloc's next size class. So the real step is the allocator bin the *node* lands in, and the reachable pathology is a payload that keeps its entry count while overflowing the node. Measure with 50 000 identical XADDs and `MEMORY USAGE`; `XINFO STREAM`'s `radix-tree-keys` gives entries-per-listpack, which is what makes a result explicable rather than merely observed. Never predict this from `len(to_redis())` — the arithmetic here would have said `+6%` and ranked the three cases in the wrong order.

**The spike belongs to the size, not to the entry.** A later 1-byte-resolution sweep (redis 7.4, 20 000 XADDs per point, same method) mapped the curve either side of that result: **~548 B/entry up to 497 B of wire, ~676 B/entry at 498–499 B, ~626 B/entry from 500 B on.** So the 678.3 above is that spike, and reading it as "unstamped entries are expensive" is the wrong lesson — an entry is expensive when its *wire size* lands on 498–499 B, whatever put it there. Two consequences. Any field whose populated and empty forms straddle that band must be measured in **both** shapes, which is the rule the paragraph above already states for a different reason. And a change of a few bytes anywhere else on the curve is close to free: the same sweep put every non-spike delta inside ±1 B/entry, which is how the ask-time `queued_at` switch (a 3 B shrink, µs → ms resolution) was cleared — it does not move the curve, it only shifts which titles land on the spike.

---

## Concurrency Model

Single asyncio event loop. All I/O is async. yt-dlp extraction is offloaded to the `YtdlpPool`'s `ProcessPoolExecutor` (`YTDLP_POOL_WORKERS`, default 4), and `-analytics` chart rendering to a **second, separate** one-worker pool (`src/chart_pool.py`) — see [Analytics rendering](#analytics-rendering) for why it is a process and why it is not the yt-dlp instance.

The analytics archive read takes its **own `Semaphore(1)`** rather than a share of `history_archive`'s `_read_slots`. That budget is `_READ_CONCURRENCY = 2` against a `max_size=4` pool, sized when `leaderboard()` and `stats()` were its only takers; the analytics aggregate is the heaviest of the three, and a third consumer there is what makes the drainer's starvation reachable. The render runs **after** that slot and its connection are released.

```mermaid
flowchart TD
    EL["asyncio Event Loop (main thread)"]

    subgraph PerGuild["Per-guild tasks"]
        PLAYER["_player — MusicPlayer.loop()"]
        RESTORE["_restore_task — _restore_state()"]
        PREF["_prefetch_task — _prefetch_next_song()"]
        PROG["_progress_task — _progress_updater()"]
        HB["_heartbeat_task — _heartbeat_updater()"]
        DEB["_pause_debounce_task"]
        ALONE["alone-timer — VoiceWatchdog._countdown()"]
    end

    subgraph BGTasks["Fire-and-forget tasks"]
        EPREF["prefetch_stream (one per enqueued single)"]
        REC["_restore_guild (one per guild on on_ready)"]
        FIN["NP finalize / one-off edits\n(held in _background_tasks)"]
    end

    subgraph ProcTasks["Process-wide tasks"]
        DRAIN["history-outbox-drainer\n(one per process; wake-on-notify + 30s tick;\nsupervised via done-callback)"]
    end

    subgraph ProcPool["ProcessPoolExecutor (YTDLP_POOL_WORKERS, default 4)"]
        YTDLP["yt-dlp extractions — _ytdlp_extract()"]
    end

    EL --> PerGuild
    EL --> BGTasks
    EL --> ProcTasks
    EPREF -->|run_in_executor| YTDLP
    PREF -->|via yt_stream| YTDLP
    PLAYER -->|via yt_stream| YTDLP
```

**Send pacing.** discord.py's `AudioPlayer` is a plain Python thread sleeping to a
20 ms deadline, so it competes for the GIL with everything the event loop runs. Measured
once against a stub voice client, 8 s of sends per row. The harness is not in the tree, so
these are a recorded reading rather than something a reader can reproduce from it — treat
them as the shape of the effect, not as a threshold to test against:

| Load on the interpreter | p99 send gap | Gaps over 30 ms |
|---|---|---|
| idle process | 24.7 ms | none |
| one busy Python thread | 24.6 ms | none |
| three busy Python threads | 42.9 ms | 39 |

The bot's own CPU-heavy work — extraction, chart rendering — lives in process pools, which
is why the realistic row is the middle one and why the pools are not a convenience. A
stutter report starts here: three busy *threads* in this process would be the regression,
and the harness is a `FFmpegOpusAudio` driven by `AudioPlayer` against a client whose
`send_audio_packet` only timestamps.

**Synchronization primitives:**

| Primitive | Owner | Guards |
|---|---|---|
| `play_next: asyncio.Event` | `MusicPlayer` | Song-completion signal from discord.py's audio thread (`call_soon_threadsafe`) |
| `_restore_complete: asyncio.Event` | `MusicPlayer` | `loop()` must not dequeue before restore populates the queue |
| `GuildQueue._mutex: asyncio.Lock` | `GuildQueue` (private) | Bulk queue mutations + the loop's dequeue commit (`commit_dequeue()` holds it across the start transaction's dispatch) |
| `GuildQueue._wake: asyncio.Event` | `GuildQueue` (private) | The pending-item signal a parked `get()` waits on. Set iff `_cursor < len(_items)`; `_sync_wake()` is its ONLY writer, because a stale set leaves the wait loop with no suspension point and stalls the whole event loop (I3) |
| `_np_edit_lock: asyncio.Lock` | `MusicPlayer` | Old-host edits vs retire (strip/delete is always the final write) |
| per-guild write lock (refcounted, dropped when idle) | `GuildSettings` | Every write, reset and forget of `guild:{id}:config`, one store call at a time per guild. Reads take no lock: one sequence counter stamps each commit, and a read skips fields stamped after it began ([Settings resolution](#settings-resolution)) |
| `Spotify._auth_lock: asyncio.Lock` | `Spotify` | Double-checked locking for token refresh |
| `mps.pop()` atomic gate | `MusicBot.cleanup` | Concurrent cleanup calls (stop racing voice-state event) |
| `HistoryOutboxDrainer._wake: asyncio.Event` | drainer | Outbox-push notify → drain wakeup (clear-after-wait ordering makes a racing push never lost) |
| `PostgresHistoryArchive._init_lock: asyncio.Lock` | `PostgresHistoryArchive` | Double-checked lazy pool creation + migration run (first successful `acquire()` wins) |
| `_GuildPlays.lock: asyncio.Lock` | `PlayRegistry` (src/play_placement.py) | A `-play`'s insert alone — see [Play placement](#play-placement) |

### Play placement

`-play` runs in three phases, and only the middle one touches guild state:

| Phase | Guild state | Lock |
|---|---|---|
| resolve — `queue_source`, yt-dlp, Spotify; the cold-start join beside it | none (caches keyed by query, one process-wide pool) | `_GuildPlays.resolves`, a per-guild bound on pool workers |
| insert — `queue_put` / `queue_put_front` / `queue_put_next` / `interject` | the queue, the player | `_GuildPlays.lock`, inside `asyncio.timeout(PLACE_TIMEOUT_SECS)` |
| reply | none | none |

Requests resolve concurrently and land as each finishes; a `--now` sent behind a
5,547-track collection interrupts when its own song resolves rather than after the
collection's 99s extraction. Serializing the insert is what closes the three races a
fully serialized body used to close — two interjections parking two resume tails for
one song, two cold starts each joining, two front inserts landing out of order — and
it does so at the insert, where each request re-validates rather than re-reads:

The mechanism lives in `src/play_placement.py`: the flag grammar, the voice gate both
readings share, and `PlayRegistry` — the per-guild in-flight set, its place lock, the
cold-start singleflight and the pool semaphore. The cog keeps the commands and every
reply. Its tests stay in `tests/test_musicbot.py`, because what places a song and what
the channel is told about it are one behaviour.

The argument is parsed twice — once by `play_takes_the_queue` in `before_invoke` to
decide the voice gate, once by `play()` for the body — and they agree only because both
call `split_play_args`. A flag that changes what "takes the queue" means has to be
reflected in both readings, not just the parser; at that point the gate should hand the
parsed value forward instead. `--timestamp` does not: it changes where a song starts,
never where it lands.

#### The play flag grammar

`split_play_args` consumes a LEADING RUN of options and stops at the first token that is
not one. Everything from the stopping token on is the query, verbatim — which is also the
origin `-remove` matches on, so an option lifted out of mid-line would leave a value the
user never typed. `-playnow` and `-playnext` parse their argument through the same
grammar and then force the placement, so a flag spelled there anyway is not searched for
as text and a `--timestamp` beside it still lands.

**The options are a registry, not a chain of branches.** `_PLAY_OPTIONS` is the one
place an option is declared; `split_play_args` reads it and names no option of its own.
Each `_PlayOption` carries its canonical `name` (what every message and did-you-mean
shows), the `spellings` a user may type, the `PlayArgs` `field` it sets, and either a
`constant` it stands for or a `read` that parses its value — never both, since `read` is
what decides whether the next token is consumed.

Everything else derives from that table: `_OPTIONS` maps every spelling, and
`_OPTION_STEMS` / `_NEAR_FLAG_RE` build the did-you-mean. **`field` is what makes two
options mutually exclusive** —
`--now` and `--next` both set `mode`, so the parser refuses the pair without a rule that
names either, and the refusal lists that field's options in registry order so it reads
the same whichever was typed first. Adding an option is one entry; the parser, the
refusals, the suggestions and the usage line all follow.

Three outcomes, all of which queue nothing:

- **`error`** — an option repeated, two options over one field, a value that does not
  parse or is missing, or a time at or past `MAX_START_OFFSET_SECS`. A finished sentence
  rather than an exception: a typo is not worth a traceback and a trace id. An option's
  `read` owns every message about its value, the empty case included, since only it
  knows what its value is. The bound is what keeps an unbounded digit run out of `-ss`,
  out of the play epoch and out of an embed description Discord would reject. A value is
  always the next token: there is no `--ts=1:32` form.
- **`dash_typo`** — a leading token one dash off an option (`-now`, an autocorrected
  `—next`, a `–ts`), answered with the long form it names. The exact-match lookup runs
  first, since a real `--now` also fits the near-miss pattern, and `-ts` is a real
  spelling that never reaches it.
- **an empty `query`** — reported by the command as a missing argument.

Hand-parsed rather than a `FlagConverter`, whose grammar matches flags anywhere in the
line and would lift a `--ts` out of a search term.

1. **The player is not retired.** `MusicBot.cleanup()` stamps `MusicPlayer.mark_retired()`
   through `PlayRegistry.retire_player`, which takes the place lock so the stamp cannot
   land between a put's deque write and its mirror write, and stamps anyway once that
   put's own bound expires. The synchronous history claim runs first, above every
   await, so a song that starts while the fence waits cannot be claimed. A request that
   bound that player at dispatch (`PlayRequest.mp`) and reaches the lock after
   `-stop`, a kick or the alone-watchdog is refused and says so. Without the check the
   put lands in the Redis mirror alone — the in-memory copy went with the player —
   and the next restore resurrects it.
2. **The queue's generation matches the snapshot.** `GuildQueue.clear()` bumps
   `_generation` under the bulk mutex; a request registered before a `-clear` is refused
   at the insert, the same way the playback loop's `try_commit_dequeue` refuses a
   dequeue across a bump.
3. **No command stamped it.** `-clear`, `-stop` and `-remove` name the requests they cut
   off from the in-flight registry (`PlayRegistry.inflight`, read with no await after the
   act), and each request reports itself. The stamp is a verdict of its own and not only
   a label on the two above: a `-stop` that lands before a cold-start join has no player
   to retire and no queue to bump, so without this check the channel is told the request
   was dropped and it joins and plays anyway.
4. **The author is still in voice.** `validate_commands` ran at dispatch; the resolve
   can take 99s. `voice_refusal` re-runs the same check under the lock and the
   refusal is sent after it.

The verdict is one value (`PlaceResult`) rather than a verdict beside fields the
caller has to remember to read, and a stall carries which half of the budget ran out
on the exception it raises.

**A request is placed once its checks pass, before the put, and the put is one call.**
`PlayRequest.placed` is what `-stop`, `-clear` and `-remove` read to decide whether a
request is still theirs to drop, and a command arriving while the put runs waits on the
queue mutex behind it and acts on what the put inserted, so it must neither stamp the
request nor report it stopped. A put that raises gives the request back. A collection's
head and its `follow_on` go in a single `queue_put`, so a `-remove <the link>` waiting on
the mutex takes all of it or none. `interject_flow`'s paused fallback, whose hold ends
without inserting when a `-resume` landed during the resolve, clears `placed` before
`enqueue_single` takes the lock again, so a command in between can still drop it.

The body under the lock is the put, and the `queue_position` minted on it. Rendering
is not: an "Est. playing at" walks the whole queue, and the hold is shared, so under it
one long queue's walk is time every sibling `-play` spends waiting. The confirmation is
built before the lock and sent after it is released, which also keeps a 429 on the
channel off every other request. What that costs is exactness in an estimate — a
sibling placing in between leaves the quoted time one song short, the same ±1
`enqueue_depth()` already carries against a queue the loop keeps moving.

`PLACE_TIMEOUT_SECS` exists because a Redis that accepts and then stalls holds the
write for its connect and socket timeouts, 5s each; it is outer to the lock, so a
request parked behind a stalled sibling gives up on its own clock. It is 7s rather
than 5s so that it outlives `_START_WRITE_TIMEOUT`, the 5s a song start may hold the
queue mutex for against that same stall. Equal bounds expire together, and a placer
waiting out a stalled start would report a stall of its own at the instant the mutex
it wanted was about to free. The hold is one
round trip long, so a guild bursting to `PLAY_INFLIGHT_MAX` serializes that many —
~40ms at the 2.4ms p50 the start transaction measures, and past ~300ms a trip the
sixteenth request spends its whole budget waiting. That is reported as a busy queue,
which is what it is. What it must NOT do is disconnect: a cold start refused late —
by the clock or by a verdict — tears its player down so a join that reached an empty
channel does not sit there, and once the connection is up and the queue is not empty
that reasoning is inverted, because the songs in it are a sibling's or a restore's
(`cold_start_left_something_playable` in `src/recovery.py`).

A put cancelled mid-flight may have appended in memory with the Redis write unknown,
which is why the stall notice declines to say the song is absent and points at `-queue`
rather than inviting a retry — a live process whose deque and mirror differ by one is
not the state a crash leaves, and telling the user to send it again mints a duplicate.
The queue records that divergence itself: `GuildQueue.mirror_dirty` is set when a
mirror write does not finish, and while it stands the next enqueue REBUILDS the list
instead of appending to it, the LREM shortcut is refused, and only a rebuild that
landed clears it. Without that the list keeps its wrong shape, a later dequeue's LPOP
retires an entry that is not the one it dequeued, and a `-clear` cut short leaves every
entry it thought it dropped for the next restore to find.

**`queue_position` is minted at the insert**, not at dispatch: two requests resolving
together would read the same depth at dispatch, and the depth at the insert is the
slot the song takes. `queued_at` stays the message snowflake.

**Cold starts share one join.** The first request to find no voice client creates the
guild's `-join` task (`_GuildPlays.join`); every request that finds none while it runs
awaits the same task through `asyncio.shield` — `await task` would carry an awaiting
task's cancellation into the join while another request still waits on it. A creator
whose resolve fails with nobody else holding the gate cancels its join before tearing
down, as a single cold start always did; with another participant holding, the join
and the teardown decision are theirs. A join mid-cancellation settles a tick later,
and `cold_join` skips it rather than hand it to a request arriving in that tick.
Every participant front-inserts (`front` is decided at dispatch: "the bot was
disconnected when I asked"), so all of them land ahead of the restored leftovers, the
last to place at the head — the rule two `--next`s already follow. The gate opens
when the last hold releases.

**A failed join is reported by each waiter for itself.** `join()` runs on the context
of the request that created the task and renders its own error there, so `cold_join`
returns whether this request created it: the creator stays silent (it was just told)
and every other request answers with `_join_failed_notice`, naming the song it lost.
Without that split a request could wait out a 1–4s resolve and a failed handshake and
receive nothing at all. The notice is RETURNED rather than sent, for the no-await rule
below; the drop is stamped `play.dropped_by="join_failed"` and logged before the
teardown, since `join()` swallowing its own error leaves the span no other record.

`abandon_cold_start` skips when another participant holds the gate, and the rule that
makes that last-one-out rather than both-skip is that **nothing awaits between the
decision and the hold's release**: the skipped request leaves its `AsyncExitStack`
synchronously, so the second failure sees one hold and tears down. `_resolve_and_place`
returns its notices rather than sending them for exactly this reason, and a test pins
the rule against the source.

**Two bounds, and they measure different things.** `PLAY_INFLIGHT_MAX` (default 16)
bounds a guild's requests *admitted*: its unit is one coroutine, one open span and one
typing keepalive, and past it a request is declined, raised from `play()` before
`_play`'s own `except` so it reaches `cog_command_error`. `play.inflight` is recorded
before the cap check, so a declined request carries the count it would have joined.

`PLAY_RESOLVE_CONCURRENCY` (default 2, `_GuildPlays.resolves`) bounds how many of those
are *extracting* — holding one of the process-wide yt-dlp pool's workers. The pool is
FIFO and shared by every guild, so admission alone is no bound on it: sixteen distinct
links is sixteen jobs, and with a default pool of four they occupy every worker for
four waves. What queues behind them is not only other guilds' `-play`s but the playback
loop's own in-band extractions — a lazy Spotify entry resolving at dequeue, a
dead-stream re-extraction — which is dead air between songs in a guild that did
nothing. Half the pool is the default so one guild can never hold all of it. Requests
wait on the semaphore rather than being refused: within a guild the order is fair, and
the bound is what keeps it fair between guilds. A collection is one extraction job, not
one per track, so a `--now` sits behind at most a couple of them. The semaphore is sized
when the guild's `_GuildPlays` is built, from `config.play_resolve_concurrency()`: a built
semaphore cannot be resized safely (an extra `release()` uncaps it), so a bot-setting
override reaches a guild once its in-flight requests have all retired and the next one
builds it again. The in-flight cap and the wait's deadline are read per request.

It bounds the *resolve*, which is only half of what a `-play` costs the pool. A search
resolves flat and leaves the stream to `prefetch_stream`, spawned per enqueued song and
awaited by nobody, so a burst's warms reach the pool outside this semaphore entirely.
`youtube.prefetch_warm_slot()` is their bound — half the pool, process-wide rather than
per guild, because the harm it prevents is a warm queued ahead of another guild's
in-band resolve. The playback loop's own one-ahead prefetch goes through
`_stream_source`, not this path, so it is never held behind a burst of warms.

**Order in the channel is not order in the queue.** Confirmations are sent after the
lock releases, so two requests that placed A then B can have their embeds arrive B then
A — a slow edit or a 429 on one send is enough. Each ETA is correct as of its own
insert; only the reading order drifts, and the `queue_position` each confirmation
carries is what settles it.

#### The contract a streamed collection places under

Everything above assumes one request makes one atomic put. A resolve that yields tracks
incrementally cannot: holding the lock for the length of the stream breaks the put-alone
rule, and taking it per batch makes "the generation matched at my insert" a per-batch
claim, so a `-clear` mid-stream leaves the batches already placed and drops the rest.

**This is written ahead of the code, and nothing in this tree streams a collection.** A
playlist or an album is walked whole and placed with one put
([Spotify playlist paging](#spotify-playlist-paging)). The pieces named below —
`_begin_collection_enqueue`, `_drain_collection_tail`, `put(..., expected_generation=)`,
`bump_generation()` — were built once, against an older queue, on
`task/spotify-collection-streaming`; that branch merged in 2.43.0 with its albums ported
onto the walk-then-place design and its streaming layer set aside, and `442a8d00` is the
last commit carrying it. The contract stands for whoever builds streaming again: it
inherits one rather than inventing one at merge, where two mechanisms would both answer
"may this put land?" and neither would answer "half of it did".

1. **The lock covers the first batch. The compare-and-put carries the tail.** A
   streaming request takes the place lock exactly once, for page 1, and gets one
   ordinary `PlaceResult` — retired, generation, stamp and voice are decided there and
   not again. Later batches never take it: each goes in through
   `put(..., expected_generation=g)`, where `g` is the generation page 1 placed against
   and the comparison happens inside the queue's own mutex hold. That is the stronger
   primitive for the tail, not merely the cheaper one — the place lock's read-then-put
   leaves a window the compare-and-put closes — and a guild-wide lock held across a 99s
   drain would park every sibling `-play` behind one pasted link.

   What follows from it: **the tail is invalidated by the generation counter alone**, so
   everything that must stop a stream has to bump it. `clear()` already does;
   `cleanup()` must, or a `-stop` retires the player while the drain keeps feeding a
   queue nothing will play.

2. **A partial placement reports a count, not a verdict.** `PlaceResult` stays
   per-request — it is the answer to one question asked once, and making it per-batch
   would give a request N verdicts and the channel N replies. The confirmation is sent
   when page 1 lands, because that is when the music starts and the user has waited long
   enough. The drain speaks again ONLY when it ended early: *"Queued 340 of 5,547 — the
   rest was dropped when `-clear` ran."* A clean drain says nothing further, since the
   page-1 confirmation already promised the collection. The span carries the placed
   count either way, so an early end is visible even when the channel was told nothing.

3. **The admission slot is held for the whole drain; the pool slot is not.** The request
   stays in the in-flight registry until its last batch: it is one coroutine, one open
   span and one typing keepalive, which is exactly what `PLAY_INFLIGHT_MAX` measures,
   and it is also what lets `-remove` and `-clear` name a stream that is still running.
   `PLAY_RESOLVE_CONCURRENCY` is the opposite case — it bounds what one guild holds of
   a shared, process-wide pool, so the drain releases it after each page and re-acquires
   it for the next. A `--now` arriving mid-drain then waits one page boundary rather
   than a whole collection.

Two questions this deliberately leaves to the branch, with the constraint each answer
has to meet. **What the page-1 confirmation may claim**, given `playlist_count` is
extractor-dependent and `None` on a channel page under a bounded call — whatever it
says must stay true after a mid-stream `-clear`, which rules out a bare total.

What `-remove <link>` means against a running stream is settled: a collection link
scores the tracks already queued and the request still resolving at the same tier, and
takes both ([Remove matching](#remove-matching)).

Per-guild in-memory state is shard-safe — a guild lives on exactly one shard — so none
of this reaches for Redis coordination. The exclusion is a rolling deploy, where two
instances briefly both field commands: each has its own `_plays`, so the lock, the
singleflight and the in-flight registry are per process and the races above reopen
across the pair for that window. It is the same exposure `lock:guild:{id}:recovery`
exists for, and unlike recovery this side has no Redis lock behind it.

---

## Spotify Integration

Spotify URLs are resolved to YouTube search strings before any audio work begins — no audio is ever fetched from Spotify.

**Authentication**: Client Credentials flow (app-level, no user OAuth), over `aiohttp`. The token is cached in memory **and** mirrored to Redis with its remaining TTL, so a restart doesn't force a token round-trip. Refresh uses double-checked locking on `_auth_lock`.

**Cached API methods** (all trace-instrumented):

| Method | Cache key | TTL | Returns |
|---|---|---|---|
| `track(id)` | `spotify:track:{id}` | 24 h | `"Title Artist"` search string |
| `playlist(id)` | `spotify:playlist:v5:{id}` | 1 h (playlists are user-editable) | `SpotifyPlaylist`: kept track titles, a `SpotifyTrack` display row beside each (name, artists, length, track page), the playlist's name, total length, unavailable-item count |
| `album(id)` | `spotify:album_tracks:v3:{id}` | 24 h | The same `SpotifyPlaylist` shape, plus the album's `artists` and cover `thumbnail`. Page 1 rides `GET /v1/albums/{id}`, so a one-page album is one request and takes no walk slot; later pages follow its `next` cursor inside one. Cached only when the walk counted exactly the album's `total` and kept at least one title — see [Spotify playlist paging](#spotify-playlist-paging) |

---

## Observability

Configured in `src/telemetry.py`; `setup_telemetry()` is the first call in `main()`. structlog JSON goes to stdout always; the OTLP exporters below are built only while `OBSERVABILITY_ENABLED` is true and `OTEL_SDK_DISABLED` is not — see [The observability profile](#the-observability-profile).

| Signal | Mechanism | Backend |
|---|---|---|
| Traces | Manual spans (`@_tracer.start_as_current_span(...)` decorators + context managers) on commands, playback-loop iterations, yt-dlp phases, Spotify calls, recovery; auto-instrumentation for Redis, aiohttp, and asyncpg | Tempo (via OTLP gRPC `:4317`) |
| Logs | `structlog` JSON → OTLP log exporter; `cog_before_invoke` binds `guild_id`/`user_id`/`command` contextvars to every log line in a command's scope | Loki |
| Metrics | `MeterProvider` + `PeriodicExportingMetricReader` (60 s) → same OTLP endpoint. First instruments: `musicbot.history.outbox.depth` (gauge — 0 on every drain-to-empty, refreshed from LLEN on each failed-drain retry; the alert line is depth growing across two scrapes = Postgres down longer than the drainer's backoff ceiling) and `musicbot.history.outbox.drained` (counter of entries retired, corrupt-dropped included). Instruments are API-proxy no-ops until `setup_telemetry()` runs. | Mimir |
| Resource | `service.name` (default `discord-music-bot`), `deployment.environment` = `ENVIRONMENT` | — |

Span conventions worth knowing:
- Every command invocation gets a `command.{name}` span opened in `cog_before_invoke` and closed in `cog_after_invoke` (error path ends it early).
- `player.loop.iteration` spans deliberately stay open for the full song duration (3–5 min typically) — this is expected, not a leak.
- A song's span **links** to the extraction that minted its stream URL. `_cache_stream` stamps its own `traceparent` onto the `ytdl:stream:` entry, so the link reaches whichever of the three produced it: the enqueue-time warm (a child of the `-play` that queued the song, so this is also the link back to that command), the one-ahead prefetch in the previous song's trace, or nothing at all when the URL was extracted in band — that work is already in this trace, and a self-link is noise. A LINK, never a parent, for the reason the rooting exists.
- `player.loop.iteration` is a ROOT span (`context=Context()`), so **one song is one trace**: its resolve, its stream extraction, the prefetch it launches for the next song, and every log line the loop emits while it plays. The loop task inherits the context of whatever created the player — a `-play` or `guild.restore` — so an inherited parent files every song a guild ever plays under that one command, in a trace that never ends. The id is what the Now Playing card and the playback-error notice both print.
- The alone-countdown span covers only the post-sleep decision so it doesn't sit open for the countdown.
- Error embeds include a `trace: {trace_id}` footer (`util.trace_footer`) for cross-referencing user reports with Tempo.
- `shutdown_telemetry()` force-flushes on close, run in an executor because it can block up to 30 s.

### The observability profile

Telemetry export and the stack that receives it are **opt-in and default off**, behind
one switch, the way the [history archive](#history-archive-tier) is.
`OBSERVABILITY_ENABLED=true` makes `setup_telemetry()` build the OTLP trace and log
exporters; `resolve_observability_profile` (`build_common.sh`, called beside
`resolve_archive_profile` by both deploy scripts and by `just services` and
`just compose`) turns the same flag into the `observability` compose profile, which
deploys `otel-lgtm`. A raw `docker compose up` reads neither flag, so it deploys the
default stack: the bot, Redis and the PO-token sidecar.

The flag gates export, not tracing. The SDK's `TracerProvider` is built either way
(only `OTEL_SDK_DISABLED=true` skips it), because the trace id it mints is what log
lines, error-embed footers and `play_history` rows correlate on; with the flag off it
has no span processor, so ended spans are dropped in-process. `-ping`'s OTEL row reads
whether the exporters are attached, and `-debug`'s container row treats a refused
Prometheus connection as the `n/a` it renders rather than a warning.

The two halves move together because either alone is a fault: an exporter with no
collector logs a WARNING and an ERROR for every batch it fails to send, and a
collector with no exporter is a ~1 GB stack holding nothing. With the flag on,
`OTEL_SDK_DISABLED=true` still turns export off, and `OTEL_EXPORTER_OTLP_ENDPOINT`
(interpolated in compose, so `.env` wins) points the bot at a collector elsewhere —
the profile still deploys the bundled one, which then sits idle.

The flag is the only thing that deploys `otel-lgtm`, and with it Grafana. The
`metrics` profile (`otelcol-metrics`, which mounts the Docker socket and so stays a
separate opt-in) is an add-on to it: the sidecar pushes into `otel-lgtm`, and
`-debug`'s Postgres cpu/mem row reads that Prometheus, so `resolve_observability_profile`
exits 1 on `metrics` while the flag is off. `otelcol-metrics` carries no `depends_on`
on `otel-lgtm`: the raw-compose recipes (`just logs`, `just ps`) read
`COMPOSE_PROFILES` but never the flag, and Compose rejects a project whose active
service depends on an inactive one. Deactivating a profile never stops what it
started, so `just down` names every profile, and `deploy_docker.sh` warns when it
finds `discord-otel-lgtm` running with the flag off.


---

## Audio Pipeline

```mermaid
flowchart LR
    YT["YouTube CDN\n(signed HTTPS stream)"]
    FFmpeg["FFmpeg process\n- Input: HTTP stream\n- Reconnect flags\n- Seek: -ss N before -i, -ss 0 after\n- Output: Opus frames (remuxed when eligible)\n- Filter chain: volume, loudness (encoder path only)"]
    Reader["discord.py reader thread\n(reads Opus frames from FFmpeg stdout\n→ YTDL.read() counts frames)"]
    VC["Discord Voice UDP\n(Opus + NaCl encryption)"]
    User["Discord Client\n(decodes Opus)"]

    YT -->|HTTP| FFmpeg
    FFmpeg -->|pipe| Reader
    Reader -->|encrypted UDP| VC
    VC --> User
```

**FFmpeg flags:**
- `before_options`: `-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -reconnect_on_http_error 5xx` — reconnects to the stream URL on drop, including when the drop is answered with a 5xx ([Mid-song reconnects](#mid-song-reconnects)); extended with `-ss {ts}` (**input side**) when the song carries a start offset
- `options`: `-vn -fec false -packet_loss 0` (audio only; the encoder stays in CELT — see [Encoder mode](#encoder-mode)); extended with `-ss 0` whenever the input-side seek is present, and with a `-filter:a` chain for a non-unity volume or a loudness mode ([Loudness normalization](#loudness-normalization)) — but never both a filtergraph and the copy codec (see below)

**Volume** takes effect on the **next** song — the FFmpeg process for the current song is already running.

**Opus passthrough.** Discord speaks Opus and most of what YouTube serves already is Opus, so `YTDL` passes `codec="copy"` to `FFmpegOpusAudio` and the stream is remuxed rather than decoded and re-encoded — saving a full lossy generation and the encode's CPU (re-measure after the CELT change; the 3.9 s per 213 s figure was taken with the encoder in hybrid mode, which costs 2.5× a CELT encode). `_passthrough_codec` (src/youtube.py) is the gate, and every clause of it is load-bearing, because `-c:a copy` also discards the `-ac 2 -ar 48000 -b:a 128k -fec -packet_loss` discord.py always emits:

| Clause | Why |
|---|---|
| no filtergraph | ffmpeg **refuses** `-c:a copy` alongside any filtergraph (exit 234, zero bytes — which the player reports as a refused stream and spends the whole retry budget on). The gate reads what `_audio_filters` actually produced rather than re-deriving why, so a filter added there disables the remux path by construction. Two sources today: a non-unity volume, and any loudness mode but `off`. |
| `audio_channels in (1, 2)` | a 5.1 serve copied verbatim reaches Discord as 6-channel multistream Opus and clients decode only the front pair, silently losing centre-channel vocals. yt-dlp ranks `channels` **above** `acodec` when sorting, so `bestaudio` does select itag 338 where it exists. Absent means re-encode. |
| `format_id` is itag `249`, `250` or `251`, bare or with a `-N` track number | packet duration. `read()` counts packets and every position surface is frames × 20 ms, but Opus may legally be 60 ms-framed — which plays at 3× speed and reads a third of its true position. The info-dict reports no frame duration, so the known-20 ms itags are named explicitly — measured for 251: 601/601 packets CELT / fullband / 20 ms / stereo off a live googlevideo stream. SoundCloud's `http_opus` is exactly the case this excludes, and its exclusion is right on quality as well: that rung is 64 kbps, below SoundCloud's own 128 kbps mp3. A video with several audio tracks (dubs) numbers them, and yt-dlp's id for the one served is the itag plus that number — `251-23`. `_passthrough_itag` reads the itag out of it, because the encode is the itag's own: measured on four such videos, every packet of `251-N`, `250-N` and `249-N` is 20 ms, one frame, stereo (249 mixes hybrid and CELT frames, which the frame count does not care about). `251-drc` is a different encode whose framing has not been measured, so any other suffix is refused. |

Measured: copy and libopus produce identical packet counts for YouTube's Opus (213.10 s of packets for a 213 s song, both), so the position math is unaffected on the passthrough path.

Two differences from the encode path are accepted, and ffmpeg warns about neither, since no encoder is instantiated to read the options: a mono source stays mono rather than being upmixed, and the source's own bitrate is kept instead of being capped at 128k (~30% more egress on a 251). The bitrate is not a quality lever in either direction: on the one 251 these figures were taken from, a 128k CELT re-encode measured about 3 dB below the copy and raising the target to 256k recovered 0.1 dB of it. Treat the 3 dB as that sample rather than as a constant — nothing in the tree re-derives it. Neither path carries in-band FEC — see [Encoder mode](#encoder-mode) for why the encode path turns it off — so the two differ by one lossy generation and nothing else.

#### Encoder mode

discord.py emits `-fec true -packet_loss 15` on every `FFmpegOpusAudio` spawn. In-band FEC exists only as LBRR inside SILK frames, so libopus answers a request for it at more than `(128 - voice_est) >> 4` percent expected loss — 8, for music — by leaving CELT for SILK/hybrid on every frame (`opus_encoder.c`, the `useInBandFEC` mode override). On music that is 8.7 dB against 39.6 dB at the same 128k target, the delivered stream is smaller (119 vs 153 kbps), and no bitrate recovers it: 510k hybrid measures 4.8 dB. The native `Encoder` discord.py uses for PCM sources carries the same defaults and lands in the same mode.

`YTDL.FFMPEG_OPTS["options"]` therefore ends with `-fec false -packet_loss 0`. They trail discord.py's fixed arguments, and ffmpeg keeps the last value of a repeated option, so they win; on the copy path there is no encoder to read them, and the packets are byte-identical with or without them (603/603, both ffmpeg 9.0 and the image's 7.1.5). The ffmpeg tier pins both facts: the shipped options yield CELT, discord.py's bare defaults yield hybrid.

Measured against the alternatives, concealment-only decode, three seeds: `-application lowdelay` ties at zero loss and loses 1.9–2.7 dB at 1–2 % loss while dropping the lookahead to 120 samples; `-packet_loss 5` with FEC off gains 1–3.4 dB under loss and costs 2.2 dB at zero loss on a 251 through the volume filter, the common re-encode. Real voice-path loss is under 1 %, so 0 stands; 5 is the knob if loss ever shows in telemetry. Turning FEC off is also what removes the last in-band-FEC argument for keeping the passthrough gate narrow: the no-FEC CELT stream is ahead at every loss rate tested, by 19 dB at 1 % and 6 dB at 20 %.

The 20 ms framing the itag allowlist stands in for is measured for 251: 601/601 packets CELT / fullband / 20 ms / stereo off a live googlevideo stream.

Where the hybrid encode fails, by octave band (SDR against the lossless source, 40 s):

| Band | Hybrid (discord.py defaults) | CELT (shipped options) |
|---|---|---|
| 0–500 Hz | 8.81 dB | 34.68 dB |
| 500–1k | 8.79 | 42.93 |
| 1k–2k | 8.71 | 41.85 |
| 2k–4k | 7.18 | 35.45 |
| 4k–8k | 2.35 | 26.49 |
| 8k–12k | −0.06 | 17.84 |
| 12k–16k | 0.53 | 12.43 |
| 16k+ | −0.54 | 5.05 |

Encode CPU for the same 40 s, user+sys: hybrid 0.70 s, CELT 0.28 s.

ffmpeg negotiates the decoder's `fltp` into libopus's `flt`, so there is no 16-bit stage on the encode path, and a source peaking at +4.5 dBFS in float round-trips at +4.5: the chain adds and removes no clipping on either path.

**Encode bitrate.** discord.py asks for 128k and the copy path discards it unread. The one
case where asking for more is worth anything is a source that has something left to give:
raising the target for a ~130 kbps Opus serve buys 0.0–0.3 dB, because the encode
saturates on what the source already threw away, while a lossless source gains 2 dB at
256k (39.6 → 41.5 measured). AAC sits between: measured against the original through
original → AAC 128k → Opus, raising 128k to 256k bought 1.1, 0.6 and 2.0 dB on three
tracks, against 0.1, 0.1 and 0.0 for the same chain through Opus 130k — AAC's own
artefacts leave the re-encode more to approximate. That is not raised either: AAC reaches
the bot as YouTube's itag 140 only when the Opus serves are gone, and from SoundCloud,
whose `hls_aac_160k` would double its voice traffic for a gain below the hybrid-mode loss
this file opens with. So `_encode_bitrate_kbps` raises it only for a lossless source, bounded by
the voice channel's own ceiling and capped at 384k — Discord's limit, where a 20 ms packet
reaches libopus's own 1276-byte per-packet ceiling. DAVE, Discord's end-to-end encryption,
wraps every Opus frame before transport encryption (`dave_session.encrypt_opus` in
discord.py 2.7.1, with `davey` installed): an 8-byte truncated AES-GCM tag, a 1–5 byte
ULEB128 nonce, a size byte and the 2-byte `0xFAFA` marker, 12–16 bytes in all. With
discord.py's 12-byte RTP header, 16-byte Poly1305 tag and 4-byte nonce on top, that is a
1320–1324-byte UDP payload — inside a 1500-byte path, and past the 1280-byte IPv6 minimum,
where `voice_state`'s `sendall` failure surfaces only as a discord.py DEBUG line.

"Lossless" is read from `acodec` **and** `ext`, because yt-dlp infers `acodec` from the
extension only for aac/opus/mp3/flac/vorbis: a direct WAV arrives with `acodec` None and
`ext` `wav`. `m4a` is deliberately not on the list — AAC and ALAC share it, and guessing
lossless there would triple the egress of every AAC file. `ext` is in
`_STREAM_CACHE_FIELDS` for the same reason `audio_channels` is: a cache hit that lost it
would silently drop those sources back to 128k. Like volume, the value is baked into the
argv, so it applies from the next song the player builds — the one after next while a
prefetch holds a built one, and the very next after an empty queue.

#### An unknown Opus itag

The passthrough allowlist names three itags, so a fourth one YouTube starts serving is
re-encoded: a lossy generation spent on a source that could have been copied, and a step
**down** from the 251 it replaced. Nothing about that is visible from the outside — the
song plays, the span carries `ytdl.opus_passthrough=false`, and no error is raised — so
`_warn_unknown_opus_itag` says so once per format id per process, for an id that leads with
an itag, whose `acodec` is Opus and which the gate refused: `774`, `774-3`, and `251-drc`
alike. A covered itag's own track forms (`251-23`) are copied and never reach it.
SoundCloud's `http_opus` rungs are Opus and excluded too, but their ids are named rather
than numeric, and their exclusion is correct on quality as well: that rung is 64 kbps,
below SoundCloud's own 128 kbps mp3.

itag 774 (Opus 256k) is the one to expect. It was absent on seven clients probed
anonymously, including `web_music` and `ios_music`; only the `android` client carries it,
and that client refuses cookies. When the warning names it:

1. Fetch one such stream and remux it with `-c:a copy` to Ogg, then read the TOC byte of
   every packet — the allowlist stands in for the frame duration the info-dict does not
   report, and 60 ms framing would play at 3× speed and read a third of its true position.
2. All 20 ms → add the itag to `_PASSTHROUGH_FORMAT_IDS` in the same commit as the line
   recording the measurement. Anything else → leave it out and deprioritize it in the
   fallback ladder instead.

When it names a suffix instead (`251-drc`), the measurement is the same and the change is
to the suffixes `_ITAG_FORMAT_ID` accepts, not to the itag set.

No speculative selector change: the allowlist is a claim about measured framing, and
widening it on anything less is how the position math silently breaks.

#### Mid-song reconnects

A song's connection can die after it has been playing for a while, and what happens next
depends on how the **reconnect** is answered rather than on the death itself. `-reconnect`
and `-reconnect_streamed` retry a stream that simply stopped, but not one whose retry comes
back as a well-formed HTTP error — so a transient 503 ended the song wherever it died, with
exit 0, no stored error and nothing in the logs tied to the audio stopping.
`-reconnect_on_http_error 5xx` is what closes that, measured against a local server that
dies halfway, refuses two retries and honours the third as a Range request:

| `before_options` | Packets delivered | Exit | Stored error | Wall time |
|---|---|---|---|---|
| a healthy stream, for reference | 153 | 0 | none | 0.05 s |
| without the flag | **77** | 0 | none | 0.04 s |
| with it | **153**, byte-identical to the healthy stream | 0 | none | 1.05 s |

Byte-identical matters more than the count: the reconnect resumes by `Range`, and a range
that overlapped or skipped would still deliver 153 packets. The ffmpeg tier pins both rows.

What the flag deliberately does not change is failure detection. A death nothing will
answer — the retry returning 403 — measures identically with and without it (77 packets,
exit 0, no error), so it still falls to `_drop_unplayable_stream_cache` rather than the
retry ladder, and a 403 on the *first* request still exits 8 with an `FFmpegProcessError`
either way. ffmpeg never retries a 403 when the list is `5xx`. The cost is bounded by
`-reconnect_delay_max 5`: a 5xx that never clears is retried after 0, 1 and 3 seconds and
then refused, so an unrecoverable song ends about 4 seconds later than it used to.

A 5xx on the FIRST request is changed, and the stream probe reaches this path: `_probe_stream_url`
maps 429 and 5xx to `UNCONFIRMED` and plays anyway. Measured against a server that answers
503 forever, one spawn goes from `exit 8, 1 GET, 0.02 s` to `exit 8, 4 GETs, 4.03 s`. A
transient 5xx on open therefore recovers instead of burning a rung of
`_STREAM_PLAY_ATTEMPTS`; a persistent one costs about 4 seconds per attempt, so roughly 12
before the failure embed where it used to fail at once.

**Required ffmpeg.** `-reconnect_on_http_error` post-dates the three `-reconnect*` flags
beside it; the `4xx,5xx` list form was added upstream around late 2020. An ffmpeg without it
fails at argv parse — `Error splitting the argument list: Option not found`, exit 8, on every
song and on every one of its attempts — so the floor is an ffmpeg no older than that. The
runtime image installs Debian's, unpinned; `-ping` reports the version a deployment actually
has.

**The timings above are ffmpeg 7.1's**, the image's, and also hold on 9.0. Ubuntu 24.04's
6.1 behaves differently on both rows, measured by CI's first run of the tier against it: it
retries a mid-song 503 *without* the flag (all 153 packets), and with the flag it keeps
retrying a death answered with 403 for about 12 seconds before ending the song. A `just
run` on 6.1 therefore recovers the same songs but gives up on an unrecoverable one about
12 seconds late rather than 4. This is why the ffmpeg tier runs in the test image, whose
ffmpeg is the runtime stage's own package, in CI and in `just container-test-ffmpeg`.

`-reconnect_on_network_error` was measured alongside and is **not** set: every network-level
death in these cases was already retried by `-reconnect`, so it changed nothing.

#### Loudness normalization

`-settings loudness` chooses how much of the level difference between songs the bot takes
out. The target is **−14 LUFS** — YouTube's own reference, so most tracks move a decibel or
two rather than being rebuilt, and a song lands where a listener already hears it.

| Mode | Filters it contributes | What it measures |
|---|---|---|
| `off` (the default, and what an unset field resolves to) | none — the filtergraph stays empty | nothing |
| `peak` | `alimiter=limit=0.891:level=disabled:latency=1` | nothing; a −1 dBFS ceiling, with everything below it untouched |
| `normalize` | `volume={gain}dB`, then that same limiter | the song's integrated loudness: YouTube's own figure when the extraction carried one, otherwise an `ebur128` scan, once per song |

`_audio_filters` (src/youtube.py) is the only place a filter enters the argv, and it orders
them volume → measured gain → ceiling: a limiter has to cap the signal the listener
receives, so a guild playing at 200 % is capped after its gain rather than before it.
`level=disabled` is required because alimiter auto-levels its output by default, which
would RAISE a quiet song. **`latency=1` is load-bearing**: alimiter reports its 5 ms
lookahead as latency, which ffmpeg answers by delaying the stream, so without that option
every sample moves — worst difference 3324 of 32768 against the unfiltered decode on
ffmpeg 9.0.2. With it the filter is transparent below the ceiling: 7.5e-09 in float, which
is four thousand times under one 16-bit step (3.05e-05), so nothing survives quantisation.
Both figures are build-dependent — an earlier reading on 7.1.5 gave 834 and 1.9e-09 — so
the tier asserts the two thresholds rather than the numbers,
and inserting the filtergraph itself is bit-exact. The ffmpeg tier measures all three.

Only `off` emits no filtergraph, so only `off` keeps the remux — the passthrough gate above
refuses `-c:a copy` alongside any filter — and `peak` and `normalize` each cost the one
lossy generation that path avoids, about 3 dB against the copy on the one sample it was
taken from ([Encoder mode](#encoder-mode)). Gain is −14 LUFS minus the
measured `I`, clamped to (−20, +12) dB: past that a track is a field recording or a
mastering error, and moving it 30 dB amplifies its noise floor into the room. A scan that
fails, times out or prints no summary yields no gain at all — the song takes the ceiling and
plays at its own level.

**YouTube's own figure comes first.** The player response yt-dlp fetches for every YouTube
video carries `playerConfig.audioConfig.trackAbsoluteLoudnessLkfs`, the loudness YouTube's
own player normalizes that track against (beside `loudnessTargetLkfs: -14`). Measured
against the `ebur128` scan on twenty-six videos from 3½ minutes to 3 hours, it agreed within
0.05 dB on every one — the scan's own print resolution — so for those songs the scan
computes a number the extraction already holds. Reading it costs no wait, no second fetch
of the audio, and has no length limit.

yt-dlp does not put it in the info-dict, so it is read at a private seam:

1. `capture_player_loudness` wraps `YoutubeIE._extract_player_responses`, whose result is
   `(player_responses, player_url)`. `_ytdlp_extract` calls it at the top of every
   extraction, in the pool worker; it is idempotent, and the parent process never imports
   the extractor.
2. `_note_player_loudness` records the figure per video in `_PLAYER_LOUDNESS`, keyed by the
   response's own `videoDetails.videoId` rather than by any argument position, first client
   to answer winning. It is total over any shape — nothing yt-dlp or YouTube changes there
   may cost an extraction. `_ytdlp_extract` empties the dict before each extraction; a
   worker runs one at a time.
3. `_lift_player_loudness`, in `_slim_info`'s loop, puts it on the info-dict as
   `loudness_lkfs` when the served format is one the figure describes: a bare itag (the
   video's only audio track, whatever the encode), or `itag-N` whose `format_note` carries
   yt-dlp's `(default)` — measured on three multi-track videos, the figure is the default
   track's level (−11.64 against a scanned −11.6, −7.40 against −7.4). A dub is a
   different recording and `-drc` changes the very thing measured, so those get nothing.
4. `loudness_lkfs` is in `_STREAM_CACHE_FIELDS`, so a cache hit carries it, and
   `_player_loudness` re-validates it on the way out of the cache: a number, finite, not a
   bool.

Everything without a figure takes the scan below, unchanged: every non-YouTube source, the
serves step 3 declines, a stream-cache entry written before the field existed, and — the
case that matters — a yt-dlp whose seam has moved. That last one fails soft by design:
`capture_player_loudness` answers `False`, songs still normalize, and each first play waits
for its scan again. Three things make it visible rather than silent:
`ytdl.loudness_source` on the song's span reads `youtube` or `scan`; a unit test pins that
the pinned yt-dlp has the method and that its source still returns `prs, player_url`; and
`just ytdl-formats <url>`, which the yt-dlp bump recipe already runs, prints the figure or
says the seam is missing.

Why a static gain rather than a normalizing filter, measured on the same loud/quiet pair:

| Approach | On the target | What it costs |
|---|---|---|
| `dynaudnorm` | no — **7 LU** still between the loud and the quiet track | — |
| single-pass `loudnorm` | no — asked for −16 and both tracks landed on −13.2 LUFS, though they landed on the SAME loudness, which is the half that matters | squeezes the loudness range, LRA 21.4 → 16.5 LU, and 55 ms on first byte |
| `volume=<gain>dB` + limiter (shipped) | yes, exactly, and LRA untouched | needs the track's loudness before the argv is assembled |

`ebur128` reads SAMPLE peak, which is the one `alimiter` holds the ceiling on, and asking
for it costs what asking for no peak costs, and well under half of `peak=true`: 0.35 s against
0.82 s (9.0.2) and 0.35 s against 0.68 s (7.1.5) on a 3½-minute 251. What a scan decodes,
local file, best of three, user+sys CPU across ffmpeg's threads:

| Input | ffmpeg 7.1.5 (the image) | ffmpeg 9.0.2 |
|---|---|---|
| itag 251, 3½ min | 0.33 s wall, 0.69 s CPU — about 650× realtime | 0.35 s, 0.61 s |
| itag 249, 3¼ min | 0.23 s wall, 0.53 s CPU — about 850× | — |
| itag 251, the 20-minute cap | 1.71 s wall, 3.75 s CPU — 700× | — |
| itag 249, the 20-minute cap | 1.09 s wall, 2.94 s CPU — 1,100× | — |
| itag 251, a whole hour (no longer scanned) | 5.3 s wall, 11.8 s CPU | 5.5 s, 9.9 s |

A scan therefore keeps two to three cores busy while it decodes, and a 249 scan of a long
YouTube fallback is about a second of it. Network aside, the decode is not free; what decides
whether a long song can be measured at all is still how its fetch is made.

**A song over 10 MB is fetched in ranges.** googlevideo serves a single request spanning
more than about 10 MB at ~33 KB/s — twice realtime — from its first byte, and that is the
request ffmpeg makes (`Range: bytes=0-`). Measured live: a 6.0 MB and a 9.0 MB file arrive
whole in 0.2 s, while a 16.2 MB one delivers 279 KB in 8 s, so a fifteen-minute song needs
about 450 s and no value of the knob reaches it. The same file asked for as
`Range: bytes=a-b` in 10 MB spans is served at 20–45 MB/s. yt-dlp downloads in the same
spans for the same reason (`CHUNK_SIZE = 10 << 20` in its YouTube extractor, surfaced as
`downloader_options.http_chunk_size`). So for a googlevideo URL whose `clen` is over
`_SCAN_RANGE_BYTES`, `_feed_ranges` fetches the spans over the
[stream probe session](#stream-probe-session) and writes them to ffmpeg's stdin, and ffmpeg
reads `pipe:0`. Everything else — a shorter song, another host, the HLS rung, which carries
no `clen` — is ffmpeg's own single request with the play path's reconnect flags. Measured
through `measure_loudness` on live streams: 37 min in 3.5 s, 42 min in 4.0 s, 61 min in
5.8 s, each within 0.05 dB of the `trackAbsoluteLoudnessLkfs` YouTube's own player response
carries for the track. The play path is untouched by the throttle: it reads at 1× and is
served at 2×.

**SoundCloud is HLS, and paced by its segments.** Its serves are `hls_aac_160k` and
`hls_aac_96k` playlists of ~10 s fMP4 segments, which ffmpeg's HLS demuxer fetches one at a
time, and none is large enough to be throttled the way a googlevideo file is. Measured live:
a 3–9 minute song scans in 1.1–2.1 s (median 1.2 s over 24 runs), and a one-hour mix in
10.8–11.3 s; past 20 minutes a song is measured from its start ([Long songs](#long-songs)).
Individual scans occasionally stall on a slow segment — 5.6 s and 7.1 s for songs that
otherwise take 1.2 — which the scan's deadline absorbs. `-http_multiple 1`,
which fetches the next segment alongside the current one, was measured against that and
left out: across 24 interleaved runs both forms had the same median, p90 and maximum, and
the option is fatal on every other demuxer (`Option http_multiple not found`, exit 8), so
it would need its own HLS gate for no measured gain. The ffmpeg tier pins that an HLS
playlist scans through the same argv as everything else.

The feed owns what the reconnect flags own on the other path. A connection that dies, or a
5xx, resumes at the byte it reached, at most `_SCAN_FETCH_RETRIES` (2) times a scan; any
other status ends it at once — a 403 is a revoked URL, and a 200 is a server that ignored
the range and is sending the file from byte 0. A feed that fails is a failed scan even
though ffmpeg exits 0 and prints a summary of the audio that did reach it: the feed's
exception is what `measure_loudness` reads, not the summary. The ffmpeg tier pins the seam
— real aiohttp ranges into a real ffmpeg's stdin, a range that dies and is resumed with
every byte delivered once, and ranges that keep dying yielding no level.

Two ways of keeping the fetch inside ffmpeg were measured and are not used. Its `concat:`
protocol over `&range=` URLs refuses the http reconnect options (`Option reconnect not
found`, exit 8), and against a local server whose last piece died mid-body it re-requested
the pieces in a tight loop — about 50,000 requests in 6 s — until killed. `-request_size`,
which makes ffmpeg issue bounded ranges itself, exists on 9.0 and not on the image's 7.1.5,
where an unknown option fails every scan at argv parse.

One observation from the measuring, a single address on a single evening: after one
video's audio had been fetched in full about five times inside two hours, fresh URLs for it
answered 403 to any range past the first megabyte. A scan is one extra fetch per song per
30 days, which is the distance the cache keeps from that, and a YouTube song with a figure
of its own is not fetched twice at all.
`measure_loudness` caches the result under `ytdl:loudness:v1:{webpage_url}` for 30 days —
what a song measures does not change, so the TTL is there because the entry is cheap to
lose, not because it goes stale. A scan that measured nothing is cached too, under the same
key for an hour (`_LOUDNESS_UNMEASURED_TTL`), so a failing song costs it once an hour
instead of on every play. Both are TTL'd and evictable, so they carry none of the
non-evictable-key obligations in
[`volatile-lru` eviction policy](#volatile-lru-eviction-policy).
Livestreams are never scanned: the scan would read until its deadline and measure whatever
it caught. yt-dlp says which those are (`is_live`, or a `live_status` of `is_live`,
`is_upcoming` or `post_live`, both kept in the stream cache). It also reports no duration for
a direct file — its generic extractor gives a SoundHelix MP3 and an Icecast stream the same
`duration: None, is_live: None` — so a source with no duration is scanned behind a check
of its own: `_read_scan_output` reads ffmpeg's input header first, and `Duration: N/A`
ends the scan before any audio is read (`_EndlessInput`, cached as unmeasured for an hour).
Measured: the MP3 prints `Duration: 00:06:12.72` (estimated from its bitrate), the stream
`Duration: N/A`, 0.25 s after the spawn; the ffmpeg tier pins both against a local server.

##### Long songs

A song longer than `_SCAN_MAX_AUDIO_SECS` (20 minutes) is measured from its first twenty
minutes: ffmpeg's own `-t` on anything it fetches itself, and on the ranged path the same
share of the file's bytes as of its length — the serves are near-constant bitrate, and `-t`
there would end ffmpeg mid-feed, which the feed would read as a broken pipe. Closing stdin is
ffmpeg's end of input, so it prints the summary of the prefix it was fed. The reading is
cached for 30 days like a whole song's, with `covered` beside `i` and `peak`: every re-scan
would read the same prefix.

The cap is measured, not assumed: integrated loudness over the first N minutes against the
whole file, on nine 43–150 minute recordings (two DJ sets, a lo-fi mix, a full album, a
classical compilation, two concerts, a podcast and a 150-minute mix), itag 249:

| Prefix | Worst error | Median error |
|---|---|---|
| 5 min | 2.9 LU | 1.5 LU |
| 10 min | 2.5 LU | 1.0 LU |
| 15 min | 1.4 LU | 0.7 LU |
| **20 min** | **1.1 LU** | 0.7 LU |
| 30 min | 1.5 LU | 0.3 LU |
| 45 min (8 long enough) | 2.4 LU | 0.35 LU |
| 60 min (7) | 1.6 LU | 0.2 LU |

The error is not monotonic — a quiet movement or a loud drop later in a recording moves the
whole — and the alternative is no gain at all, which left those nine between 0.6 and 9.8 LU
off the target. Twenty minutes is the shortest prefix with the smallest worst case, and it is
bounded work: about 20 MB of a 251, or 8 MB of a 249, and two seconds of decode.

**A scan's deadline, and what it keeps.** Once it holds a slot a scan has
`_SCAN_DEADLINE_SECS` (30 s). Past it the ranged feed is ended (stdin closed) or, for ffmpeg's
own fetch, ffmpeg is sent SIGINT — twice: it reads the first only between packets, so one
stalled inside a network read never sees it, which the ffmpeg tier pins on the real binary
(one signal leaves it blocked; the second interrupts the read, and ffmpeg prints its summary
and the closing `time=` line in about 0.2 s on both 7.1.5 and 9.0.2). A third would abort it
without the summary. The reading is kept when that line says it covered at least
`_PARTIAL_MIN_SECS` (ten minutes, within 2.5 LU above), and cached for an hour, not a month: it
is a slow fetch's reading, and a faster one would read more. Shorter, or with no `time=`
line, it is not a level. A child that does not stop within `_SCAN_STOP_GRACE_SECS` is killed.
`ytdl.loudness_covered_secs` and `ytdl.loudness_scan_stopped` on the scan's span say which
case a reading was.

So the hour-long negative cache no longer meets the songs it was written for: a long song
measures its prefix inside the deadline instead of failing at it every hour. What it still
holds is a scan that failed — a refused URL, no summary, or a stop short of ten minutes.

##### When a song is measured

**One scan per song, shared.** `measure_loudness` reads the cache and otherwise joins the
scan already running for that cache key (`_INFLIGHT_SCANS`), or starts it. The scan is its
own task under its own `ytdl.loudness_scan` span, and every caller awaits it through
`asyncio.shield`: two guilds missing the cache together fetch the song once, and a caller
that is cancelled — the prefetch, which every bulk queue mutation cancels — returns at once
without stopping a scan another caller, or the song's next play, is waiting for. The child is
spawned with asyncio rather than in an executor, so the one cancellation that reaches the
scan itself, at shutdown, kills it; a caller whose scan was cancelled under it is answered
"no level" rather than a `CancelledError` it would read as its own.

**A queued song is measured before its turn.** The one-ahead prefetch builds song N+1 only
if it was queued before song N started, so a song added while another plays — one `-play` at
a time, or `-p --next`, which hands the prefetch slot back without re-spawning it — used to
reach its turn unmeasured and scan at the song boundary. Every enqueue already spawns a
stream warm (`MusicPlayer._warm_stream`); in a normalizing guild it now goes on, after
releasing `prefetch_warm_slot()`, to `YTDL.prefetch_loudness` with the stream the warm
resolved (`YTDL.warm_stream`) and joins or starts the song's scan. That is the cached entry,
or the extraction itself for a source the stream cache never holds — SoundCloud and direct
files carry no `expire` — withheld only when the probe found the URL dead, since a scan of
it would cache "unmeasured" for an hour. It waits for the whole scan, since nobody is
listening there, and skips a song YouTube already measured, a livestream, a song that left
the queue while it warmed, and a stopped player. The scan holds no yt-dlp worker, which is
why it runs outside the warm's slot. The play that reaches the song then reads Redis, or
joins the scan still running. Bulk enqueues spawn no warm, so a playlist's songs are
measured one ahead by the prefetch, as before.

**A YouTube fallback is scanned on its itag 249.** A YouTube song reaches the scan only
without a figure of its own — a moved capture seam, a non-default track, a `-drc` serve, a
stream-cache entry older than the field — and `_scan_target` then reads the served track's
itag 249 (`251-23` → `249-23`) instead of the 251 that plays. The retry ladder keeps three
rungs, and on a typical video they are 251, 140 and 250 (both videos checked live), so the
worker lifts the 249's URL on its own (`_lift_scan_url`, `scan_url` in the stream cache:
one more signed URL, about 1.2 KB, on every YouTube entry without a figure, whatever the
mode). A song without one scans what plays, as does any other serve (`-drc`
is a different encode of the very thing measured; SoundCloud's rungs are not itags). Measured on eleven videos, 249
against 251:

| | 249 against 251 |
|---|---|
| integrated loudness | within 0.1 LU on all eleven (the summary prints one decimal), and within 0.07 of YouTube's own figure |
| bytes fetched | 35–42 % |
| decode | 1.6× faster (3.4 s against 5.3 s for an hour, on 7.1.5) |
| sample peak | 0.5 dB lower to 2.9 dB higher — which only `ytdl.normalize_headroom_db` on the span reads |

The ffmpeg tier pins the codec half on a synthesized signal: a 50 kbps and a 160 kbps Opus
encode of it measure within 0.2 LU of each other. The 249 URL comes from the same extraction
as the one that plays and is not probed; one that answers 403 is a failed scan, cached as
unmeasured for an hour.

**At most two scans run at once** (`_SCAN_CONCURRENCY`, `_scan_slot()`, process-wide).
A scan of audio that arrives faster than it decodes — any long googlevideo file — is
CPU-bound, and one keeps about two cores busy (ffmpeg's demux, decode and filter threads):
one 60-minute itag-251 file scanned locally on the image's ffmpeg 7.1.5, 12 vCPUs:

| Scans at once | Wall per scan | Cores busy |
|---|---|---|
| 1 | 5.3 s | 2.2 |
| 2 | 6.6 s | 4.5 |
| 4 | 6.1 s | 8.5 |
| 8 | 7.9 s | 10.9 (saturated) |

Eight at once on an 18-core laptop each took 9.2 s, so every one of them missed an 8 s bound,
and each such miss was a song cached as unmeasured. Two keep most of a small host for the
per-song encoders, at the price of a queue: a scan's own deadline starts once it holds a
slot, and `ytdl.loudness_scan_queued_secs` on its span says how long it waited. A play
waiting on a queued scan is still bounded by the knob below.

**`LOUDNESS_SCAN_TIMEOUT_SECS` (8.0) bounds the wait, not the scan.** A play waits at most
that long and then starts at its own level under the ceiling (`ytdl.loudness_source =
pending`); the scan carries on to its own deadline (`_SCAN_DEADLINE_SECS`, under Long
songs), and what it measures is cached for the song's next play.

A track whose peaks leave less headroom than its gain lands short of the target: the
limiter holds back the difference rather than clipping, so a 20 dB-crest recording measured
at −23.3 LUFS comes out at −20.4 rather than −14. The span carries
`ytdl.normalize_headroom_db` beside `ytdl.normalize_gain_db` so the two can be read against
each other. Capping the gain at the headroom instead was measured and is worse — the same
track lands at −21.3 — because the limiter does deliver real loudness, so the gain is asked
for in full.
A changed mode applies from the next song the player BUILDS, because the gain is baked into
the argv: the song after next while a prefetch holds one already assembled, and the very
next song when the queue was empty and nothing was prefetched.

Considered and left out:

- **Measuring during the first play** — needs a filter or an in-process decoder, and leaves that first play unnormalized.
- **The per-format `loudnessDb`** in `streamingData.adaptiveFormats` — relative to the target rather than absolute, and using it means matching the served format back to its entry by itag, track and DRC flag. The track figure is the same number for the serves it is trusted for, and the scan covers the rest.
- **Per-listener gain** — Discord has no such control.
- **Album normalization** — AES TD1008 prefers one gain for a whole album when it plays in order, so its quiet tracks stay quiet against its loud ones. That gain is the loudest track's, which needs every track's loudness before the first one plays, and the queue resolves one song ahead: a Spotify album is queued as unresolved entries, and the YouTube video each becomes is not known until it is next. It would also have to give way the moment the album stops playing in order — a `-p --now` interjection, a shuffle, a removal — which the queue does not track as a property of its entries. Track normalization is what every major service does by default.

**Position tracking**: the reader thread calls `YTDL.read()` once per 20 ms Opus frame; the subclass counts frames, giving `elapsed_secs` (frozen automatically during any pause or stall) and `position_secs = start_offset + elapsed_secs` — the single source of truth for the progress bar, presence timestamps, and the paused card.

**Timestamp seek**: a `?t=N` URL parameter is carried on `QueueObject.ts` → FFmpeg `-ss N` → recorded as `YTDL.start_offset` so position surfaces and the backdated `play_start_epoch` agree.

The seek is deliberately **two-pass**, and both halves were measured before shipping — each single-sided form is wrong in one direction:

- **output side alone** (`-ss` after `-i`): accurate, but ffmpeg opens the stream at 0:00 and decodes its way to the offset, so a crash-recovered song 40 min in pulls 40 min of audio through the CDN before its first frame.
- **input side alone** (`-ss` before `-i`): a real HTTP range request, but it lands on the nearest webm cluster **before** the target — measured 5–10 s early across offsets, on live googlevideo and on the same stream saved to disk, under both libopus and copy. `-accurate_seek` is already the default and does not fix it. Since `position_secs = start_offset + elapsed`, that error would land on every position surface and a `-playnow` resume would replay audio.

Shipping form is `-ss N` before `-i` **plus** `-ss 0` after it: the range request is kept, and the output-side threshold drops the pre-roll it lands in (that pre-roll carries negative timestamps, which is what makes 0 the right threshold). Measured back to ±0.02 s at every offset.

---

## Per-Guild State Machine

```mermaid
stateDiagram-v2
    [*] --> Idle : MusicPlayer created\n(cog_before_invoke)

    Idle --> WaitingForSong : loop() started\n(_restore_complete set)

    WaitingForSong --> ResolvingSource : song enqueued\n(queue.get() returns)

    ResolvingSource --> Streaming : _resolve_source() complete\n(YTSource → QueueObject)

    Streaming --> Playing : commit_dequeue() ok\nvc.play(YTDL)

    Playing --> Prefetching : after= callback wired\nprogress task ticking

    Prefetching --> WaitingForEnd : _prefetch_next_song() running

    WaitingForEnd --> Playing : play_next set\n(prefetched_song available)
    WaitingForEnd --> ResolvingSource : play_next set\n(no prefetch available)
    WaitingForEnd --> WaitingForSong : play_next set\n(queue empty after song)

    Playing --> WaitingForSong : stream error (None YTDL)\nskip to next

    WaitingForSong --> [*] : idle timeout\nor cleanup()
    Playing --> [*] : cleanup() / alone timer / eject
```

---

## History Archive Tier

Long-form context for the durable play-history tier. Source comments in
`guild_history.py`, `redis_client.py`, `history_archive.py` and `config.py` carry
the invariant and link here for the reasoning behind it.

The archive is **opt-in and default off**, and that flag is the only switch.
`HISTORY_ARCHIVE_ENABLED=true` turns the application side on; `resolve_archive_profile`
(`build_common.sh`, called by every deploy path) turns it into the `archive` compose
profile, which deploys `postgres` and the `db-migrate` one-shot. Compose cannot derive
it — profiles activate only from `COMPOSE_PROFILES` or `--profile`, and interpolation
has no value-conditional form — so a raw `docker compose up` deploys the default stack
whatever the flag says. A default deployment collects nothing long-term: no outbox
writes, no drainer, no `POSTGRES_URL` requirement. The flag — never the presence of
a URL — is what constitutes consent, which is why `setup_hook` reads it first, and
why a set `POSTGRES_URL` is explicitly ignored while it is off.

Enabled, the write path is: `GuildHistory.add()` → one Redis transaction that
LPUSHes the display list, LTRIMs and PERSISTs it, and XADDs the same wire bytes
onto the `history:outbox` stream → `notify()` the drainer. Song end therefore costs
exactly one Redis round trip and never awaits Postgres. The drainer then replays
its pending IDs, reads new ones, `INSERT … ON CONFLICT DO NOTHING`, and settles by
`XACK`+`XDEL`.

Four rules on the outbox are load-bearing rather than stylistic:

1. **Settle by ID.** `XACK` then `XDEL`, in that order. The reverse leaves a
   tombstone — an ID pending with no body — which replays forever.
2. **Never `XTRIM MAXLEN`.** MAXLEN means "keep the newest n", so a re-send after
   concurrent `XADD`s destroys a second tranche. `MINID` names an absolute ID and
   is inert on re-send.
3. **Always `approximate=False`.** redis-py's default trims to node boundaries,
   which on a small real stream trims nothing while reporting success — and
   fakeredis models it as exact, so a green unit test proves nothing here.
4. **`XTRIM` is blind to the PEL.** Anything that destroys entries must `XACK`
   them first or they replay forever.

An enabled archive that cannot durably record refuses to serve: `ensure_outbox_group`
aborts **startup** on a `WRONGTYPE` at `history:outbox`, the same policy as `setup_hook`
refusing an enabled archive without `POSTGRES_URL`. That check has to live at startup
because `push_history` is `@_guild_op`-wrapped, so the same error there would be
swallowed into one warning per song while both legs of its transaction failed. With the
archive disabled the key is inert — `setup_hook` never creates the group (that would
MKSTREAM the non-evictable key into existence) and a leftover is downgraded to a
warning.

The read side is `-leaderboard`, the only production reader of `play_history` rows
(`-ping`'s liveness probe is the other user of the pool). Two `GROUP BY` aggregates
— requesters and songs, both ranked by `sum(played_secs)` — run on **one** pooled
connection out of the `max_size=4` pool the drainer and `-ping` also draw from.
Songs group by `webpage_url` rather than title (titles drift, the URL is stable
identity) and the displayed title is simply the most recent one. The unknown
sentinels — `requester_id` 0 and `webpage_url` `''` — are excluded, since each would
merge unrelated plays into one top-10 row. A single `$3` cutoff parameter serves both
all-time and windowed boards: all-time passes `to_timestamp(0)`, the wire format's
floor, so the inclusive compare excludes nothing, while any real cutoff also excludes
epoch-0 unknown-time rows by definition. Entries still in the outbox are ignored: the
boards lag song end by the drain, which the help copy says rather than promising
real-time numbers.

**Each aggregate is two passes, and that is load-bearing.** Picking the display
name/title inline with `(array_agg(x ORDER BY played_at DESC, id DESC))[1]` makes it
an *ordered* aggregate, and an ordered aggregate removes hash aggregation from the
planner's options entirely: both boards then plan as `GroupAggregate` over a full sort
of every matching row, and `array_agg`'s state is not `work_mem`-bounded and cannot
spill. Measured at 3M rows: 6.8 s, 140 MB of external merge, and 431 MB RSS in one
backend for a single large group — enough to OOM a co-resident Postgres. Aggregating
first and resolving the ten winners through `LATERAL` keeps it a `HashAggregate` with
no temp files and no per-group state (300k rows: 880 ms → 53 ms, identical output).

The `LATERAL` leg rides `play_history_recent` and then filters, so it walks back to each
winner's newest play: cheap for a song still in rotation, proportional to the guild's
history for one that ranks on old plays alone. That worst case measured 111 ms at 300k
rows — still 8× better than the ordered-aggregate form. A
`(guild_id, webpage_url, played_at DESC, id DESC)` index would turn the walk into an
exact seek, at write amplification on an append-only table the drainer writes to
continuously; not worth it at these numbers. The leg deliberately carries no cutoff:
the totals are about the window, the title is the song's current name, so a play
outside the window still supplies it (pinned by `test_windowed_board_names_a_song_by_its_newest_title`).

**Three bounds, because this is the pool's only user-triggered traffic.** `max_concurrency(1, guild)`
serializes per guild; a 60 s Redis cache (`leaderboard:v{n}:{guild_id}:{days}:{top_n}`) collapses
repeats of the *same* window, though `--days` is a 0–3650 axis so it is not a rate
limit; and `_READ_CONCURRENCY = 2` against `max_size=4` keeps reads off the last
connections so a burst cannot starve the drainer — measured, 64 concurrent boards
pushed `insert_batch` from 11.8 ms to a 10 s acquire timeout and into backoff. A
`_READ_DEADLINE_SECS` bound covers the whole operation including the wait for a slot,
since two statements on one connection are otherwise bounded only by
2 × `command_timeout` — longer than the drainer's entire `DRAIN_DEADLINE_SECS`.

There is **no quarantine counter**. With the schema lock, a data-caused refusal is a
CHECK violation, a `DataError` or a `webpage_url` past the 2,704 bytes a
`play_history_dedup` index row can hold (`ProgramLimitExceededError`), all named in
`_POISON`; anything else is genuinely transient and redelivers forever rather than being
dropped. A growing outbox is the visible symptom, and `HISTORY_OUTBOX_MAX` plus the depth
gauge are what page on it.

Two operational hazards the stream transport introduces. `DEL history:outbox` — the
remedy the upgrade note asks operators to perform — also destroys the consumer group,
after which every read fails identically forever; `_read_batch` therefore heals
`NOGROUP` itself rather than relying on startup. And `SWEEP_MIN_IDLE_MS` must exceed
`DRAIN_DEADLINE_SECS * 1000`, because under a shared consumer name "idle" is measured
from last delivery, so a shorter value reclaims a live sibling's in-flight batch
mid-insert.

Exactly-once `play_history_rejected` recording used to come free from the drainer
lease, since only one process could hold a poisoned batch. Under a stable consumer name
two drainers can replay the same pending entry and both fail it, so exactness moved into
`_REJECT_SQL`'s `ON CONFLICT ON CONSTRAINT play_history_rejected_dedup` — it matters
because `just db-rejects` reports that table's contents, so two rows must mean two
poisoned entries, never one seen twice.

**Disabling the archive does not erase anything.** `push_history` still PERSISTs
`guild:{id}:history` in both modes, so an operator who reads "nothing is written to
long-term storage", is later asked to erase a user's data, and removes the
`postgres-data` volume deletes nothing at all — the only copy is the Redis list.

The consumer name is **stable, not per-process**. The PEL belongs to the name, so a
starting process inherits whatever its predecessor left in flight and recovery
needs no lease, TTL or housekeeping. Two live drainers are safe by construction:
`>` hands them disjoint entries, and the pending replay hands them a shared set
that `ON CONFLICT DO NOTHING` collapses. Concurrency costs duplicated work, never
destroyed plays — which is the property the earlier `history:drainer` lease could
not offer, since a positional `RPOP` retire could delete entries the popping
process had never archived.

### History read path

**`-history` is served from the capped Redis list alone, in both archive modes.
Postgres is deliberately not on this path.**

The arithmetic that makes reading one leg complete: `musicbot.HISTORY_MAX_LIMIT`
(the command's ceiling) is pinned to `HISTORY_CACHE_LIMIT` (50), `push_history`
LTRIMs the list to exactly that many entries on every write, and `get_history()`
reads that whole window. So the Redis leg carries a slot for every play the command
can be asked for, and an archive read could only add rows *older* than the window
or duplicates of rows already in it. The list is also written synchronously at song
end, ahead of the drain, so it **leads** the archive rather than lagging it.

An earlier three-tier merge (Postgres-primary, freshness-merged against Redis and
the deque) was removed. Its complexity was entirely reconciliation the single-leg
read does not need: µs-truncated `timestamptz` against raw `time.time()` floats,
and an archive leg that looked full while the newest plays were still in the
outbox.

Two details that look like flaws and are not:

- **"A slot for every play", not "every play".** The ceiling equals the window, so
  there is no headroom: anything that occupies a slot without yielding a renderable
  play shortens the page by one. Two things can — an entry `get_history` drops as
  corrupt, and a duplicate `recent()` dedups. The second is reachable, because
  `create_redis_pool` sets `retry_on_error` and the LPUSH is not idempotent, so a
  timeout after the server applied `EXEC` re-sends the pipeline. This is stated
  rather than hidden: trimming to a margin above the ceiling would buy a one-row
  edge case at the cost of the "retention cap == display cap" identity the
  command's own help copy states to users.
- **The deque is merged, not a fallback.** As a second leg it can only *add* depth.
  Reaching it only when the leg above came back empty let a single Redis row
  suppress the whole cache — reproduced at Redis-erroring / cache-holding-9, where
  `recent(10)` returned 1 where the pre-archive code returned 9.

Dedup is on the **whole entry**, not `(played_at, url)`. Both legs carry the same
object's values (JSON round-trips a double without loss), so a full-value
comparison is exact. The narrower key collapsed genuinely distinct plays: `played_at`
defaults to `0.0` for entries predating the timestamped wire format, so two
different plays of one song keyed `(0.0, url)` became one.

`-history` is additionally capped at one render per guild
(`max_concurrency(1, guild, wait=False)`). It is the heaviest send in the bot — up to
8 song embeds plus the prepended Now Playing block — so unbounded concurrent renders
rate-limit a guild out of its own channel. `wait=False` is load-bearing: queueing the
extra invocations behind the first still issues every send, so they must be declined
outright, and `cog_command_error` renders the resulting `MaxConcurrencyReached` as a
notice rather than an error embed.

The single-leg rule is specifically about **`-history`'s recent-window read**, not
about the archive being unreadable. `-leaderboard` (see
[the archive tier](#history-archive-tier) above) is a production reader
of `play_history` and is the first: it aggregates over unbounded history, which the
50-entry window cannot answer, and the read-path rule sanctions exactly that —
Postgres backs the commands that need the permanent record.

`PostgresHistoryArchive.recent()` still has **no production caller**. It is the durable
record's row-level read side, exercised by the `pg` tier and available to tooling; the
archive's own query is served by the `play_history_recent` index with no sort node. Planning it
off `play_history_dedup` instead adds an Incremental Sort that must consume an entire
equal-`played_at` group before emitting `LIMIT 50` — and with backfilled rows all
landing on the epoch-0 sentinel those groups are large. Measured 37x slower: p50
49.98 ms vs 1.34 ms, ~9,900 buffers per call.

The Redis read is bounded at `_READ_TIMEOUT_SECS` even though `GuildRedisStore`
swallows its own errors — swallowing turns a *failure* into `[]`, but a
connected-and-unresponsive server produces no error to swallow and the pool sets no
socket read timeout. A slow tier must cost depth, never an error embed.

### Redis memory bounds

Four kinds of key carry no TTL and are therefore never eviction candidates under
`volatile-lru`: `guild:{id}:history`, `guild:{id}:config`, `bot:{application_id}:config`
and `history:outbox`. The bot hash is one per application and bounded by the number of
bot settings, so it cannot grow. Once they fill
`maxmemory` with no TTL-bearing key left to evict, Redis rejects **every** write
with OOM — state, queue and cache alike — and each store method swallows it and
logs, so persistence degrades silently rather than crashing.

Only the **outbox** can reach that state by growing. The history lists are bounded
at `HISTORY_CACHE_LIMIT` per guild, so their total scales with guild count
(~24 KB each, ~24 MB across a thousand), not with runtime. The config hashes are
bounded by the number of settings that exist — eight fields and the `writer_app_id`
stamp, 272–304 bytes with every field set (`MEMORY USAGE` on `redis:7-alpine` 7.4.11,
listpack-encoded), per guild that has chosen one — so they scale with guild count even
more weakly (~3 MB across ten thousand guilds that set everything) and cannot grow on
their own at all. The outbox is near-empty
whenever the drainer keeps up and grows for the whole duration of a Postgres
outage, at ~625 bytes per play — so the bundled 256 MB budget holds roughly 429k
un-archived plays. `HISTORY_OUTBOX_MAX` is the opt-in bound on it; it defaults to
unbounded because dropping entries there is real data loss, and with the lists
capped a dropped outbox entry has no second copy anywhere.

**The caveat the "function of guild count" phrasing hides:** the trim is *lazy*. It
runs inside `push_history` and nowhere else, so a guild that stops playing keeps
whatever oversized list it already had, forever, and no TTL path touches it. On a
deployment upgrading from a build that never trimmed, a dormant guild holding 100k
entries is ~49 MB, permanently, in a key `volatile-lru` can never evict. Only a
further play — or a manual `DEL` — reclaims it.

`outbox_depth` under-reports whenever entries were destroyed while still pending —
which is exactly when plays are being lost. The cap's ack-before-trim rule is what
prevents that; without it the depth alarm goes quiet during the incident it exists to
catch. The cap's MINID discovery also pages at `CAP_PAGE` and converges across passes:
a single `XRANGE COUNT=<overage>` would scale with the backlog (~240 MB in one reply
against a 500k-entry outbox), which is the stream re-creation of the 206 MB
`RPOP key 490000` incident.

A Redis memory/eviction alarm is still owed. Never switch to `allkeys-lru` as a
workaround: it makes the outbox evictable, and an evicted entry is a play that
vanishes with no error, no `play_history_rejected` row and no log line.

### Postgres credential handling

`docker-compose.yml` falls back to `POSTGRES_PASSWORD=password` so that
`docker compose up` works with nothing configured but `DISCORD_TOKEN`. That is a
first-run convenience and a liability everywhere else, so the bot detects it and
complains loudly: a startup ERROR, plus an owner-only row on `-ping`. It is only
defensible because the compose `postgres` service publishes on `127.0.0.1` — an
unauthenticated-in-practice database reachable from the network would not be an
acceptable default at any level of warning.

`.env` is the **one** supported place the real password is set: written by
`./setup_env.sh`, read by compose and by `just run`'s DSN derivation.

A per-install secret — a generated file behind `POSTGRES_PASSWORD_FILE`, or having
the `db-migrate` one-shot run `setup_env.sh` — was proposed and **declined**. It
adds a second secret store for a value that is set once at install and effectively
never rotated (Postgres reads `POSTGRES_PASSWORD` only when initializing an empty
data directory, so changing it later means `ALTER USER` either way). The exposure
it targets is instead carried by the loopback binding and the two warnings.

`using_default_postgres_password()` is scoped to the DSN shape that decision
produces — a password in the DSN userinfo, assembled from `.env` — and reads it out
of `POSTGRES_URL` rather than `POSTGRES_PASSWORD`, because the bot only ever sees
the assembled DSN. **Do not re-add asyncpg's full resolution ladder.** The cost of
the narrow scope is fail-open (the advisory goes quiet) for three hand-written DSN
shapes asyncpg accepts and this misses: `?password=` in the query string, a password
containing an unescaped `@`, and `PGPASSWORD` in the environment. None is reachable
from compose or `just run`.

The advisory is **owner-gated on `-ping`**. That command carries no permission check
and answers to `-status`, `-health` and `-l`, so an ungated advisory would confirm to
every member of every guild — permanently, in Discord's retained history — that this
host runs the public default. The value is a public constant in a GPL repo; the leak
is the confirmation, not the string. The `is_owner()` await must also be reached only
when the advisory exists: `MusicBotApp` sets neither `owner_id` nor `owner_ids`, so
discord.py falls through to
`application_info()`, a REST GET that retries ~25 s on a 5xx and then raises — ahead
of the skeleton send the command promises is immediate. `util.is_operator` turns the
raise into a denial and skips the call for 60 s after one fails.

The default lives in six places with nothing linking them: `src/config.py`,
`build_common.sh`'s preflight, three `docker-compose.yml` service interpolations, and
the justfile's DSN derivation. Every drift fails **open** — rotate one and the
detector goes quiet while the deployment still runs on a known credential, or the
`just` recipes build a DSN the database rejects, surfacing much later as a drainer
backoff loop because the archive connects lazily. `tests/test_config.py` is the only
thing holding the six together.

The detector reads the bot's DSN; it cannot observe the server. A detector that could
not be fooled would attempt a connection using `DEFAULT_POSTGRES_PASSWORD`, at the
cost of a login attempt per render.

### History backfill

`src/backfill_history.py` copies pre-archive `guild:{id}:history` entries into
`play_history`, stamping the real guild id from the key (legacy entries parse as
`guild_id=0`, so every guild's rows would otherwise collide on the dedup index). It
inserts directly rather than through the outbox, which would bury the live drain
behind a historical backlog.

It must run **before** this build is deployed, and that window is unforgiving:
`push_history` LTRIMs each list on that guild's next song end, destroying the only
copy of exactly what the tool exists to move. The window is per guild, has no flag to
check and nothing to undo. "This build", not "the archive build" — the cap is not
part of the archive tier, so an operator who never opts in is on the same clock and
simply has no backfill to run.

Three operator-safety properties were learned the expensive way and are easy to
regress:

- **Exceptions are counted, not propagated.** An early version let them escape: one
  `WRONGTYPE` from a stray key killed the run, every guild later in SCAN order went
  unattempted, and the summary never printed (it sits after the `try/finally`), so a
  partially-applied migration surfaced as a bare traceback missing a different set of
  guilds each run.
- **`short_guilds` and `skipped_keys` are fatal to `ok`.** They were once warnings
  that still folded the guild into the success count, so a run that had just watched
  plays disappear printed a clean summary and exited 0 — and
  `just db-backfill && ./build_docker.sh` gates on that exit code.
- **Reconciliation is by identity, not by count.** `push_history` LPUSHes and LTRIMs
  in one transaction, so a list already at the cap keeps its length exactly while each
  song end destroys one unread tail entry. A count check sees nothing; re-reading the
  tail bytes is what catches it.

## Subsystem Invariants

Long-form context for invariants outside the archive tier. Source comments state the
rule and link here for the reasoning.

### Redis connection pool

`create_redis_pool` builds a `BlockingConnectionPool` of 20 connections. A call past the
cap waits up to 10 s (`_POOL_WAIT_SECS`) for a connection to come back, then fails with
redis-py's `ConnectionError("No connection available.")`, which `@_guild_op` swallows
like any other Redis error. The wait is in `get_connection`, before `call_with_retry`,
so it is never re-sent. The burst that reliably passes the cap is `on_ready`'s: one
`restore_guild` per guild in one tick, each opening with the recovery lock's `SET NX`.
redis-py's `ConnectionPool` raises `MaxConnectionsError` past its cap instead, which
`@_guild_op` would turn into a skipped restore for every guild past the twentieth.
fakeredis has no pool, so only the redis tier reaches the cap: `TestConfigReadsSurviveTheConnectionCap` fans 60 config reads and 60 lock takes out
at once.

### Redis connection retry

The pool's `retry_on_error` must name **redis-py's** `ConnectionError`/`TimeoutError`,
not the builtins of the same name — redis-py's derive from `RedisError`, so the
builtins match nothing it ever raises. The retry object must also be the **asyncio**
`Retry` (`redis.asyncio.retry`), not `redis.retry`: the two classes share a name, a
constructor and their attributes, but only the async one awaits. The sync class's
`call_with_retry` returns an un-awaited coroutine, so nothing raises inside its `try`
and the error escapes outside the retry loop entirely.

Every assertion on the *configuration* passes under both classes. This pool was
configured for three retries and performed none for a year, with a green suite; only
counting attempts against a real connect distinguishes them. Without an explicit
`Retry`, redis-py also synthesises `Retry(NoBackoff(), 1)` for a non-empty
`retry_on_error` — one immediate reattempt and no backoff.

**A write that a re-send would apply twice is sent once.** The pool's `socket_timeout`
is redis-py's own 5s default, written out, and the policy above re-sends a call whose
reply timed out or whose connection dropped. Either can happen after the server
applied the command. Measured against a real server through a proxy that delivers each
command at once and holds the reply past the timeout: one single-entry push left four copies
in the list, and one whose second attempt answered in time reported success with two.

`send_once()` sets a context variable for the task that enters it, and the pool's
`Retry` reads it through its `is_retryable` hook, so a failed attempt inside the block
is raised instead of re-sent. The five list writers run under it:
`push_queue_batch`, `push_queue_front`, `pop_queue`, `pop_queue_and_start_song` and
`remove_queue_entries`. A failure reports not-landed, `GuildQueue` marks its mirror
stale, and the next song start rebuilds the list. The flag also covers the connect and
the health-check PING inside the block, so a write that finds a dead pooled connection
fails instead of reconnecting, and the same rebuild repairs it.

The unpark a command sends before it stops the live song (`unpark_live`) runs under it
too, although a re-send would not apply twice: one landing after the next song's start
transaction would delete that song's park. A failure leaves the park for the loop
([the parked song](#the-parked-song)).

Three writers keep the retry:

- **The rebuilds** restate the whole list, so a re-send lands the same list.
- **`push_history`**: a re-sent push shows one play twice in `-history`, where a lost
  one would drop it, and the outbox copy dedups on `play_history_dedup`.
- **`acquire_recovery_lock`** checks a refusal against the key before believing it,
  because a re-sent `SET NX` answers None to its own token.

### yt-dlp client strategy

The bot names **no client of its own**: `_EXTRACTOR_ARGS` passes `default`, which is
yt-dlp's own list, and subtracts from it. Upstream moves its default when YouTube breaks
a client, and a hardcoded name would pin us to one nobody is defending. At the
2026.11.23 pin `default` is `tv_samsung,visionos` (`_DEFAULT_CLIENTS` in
`yt_dlp/extractor/youtube/_video.py`; `visionos` alone without a JS runtime), and **every
client name in this section is a snapshot to re-verify on each yt-dlp bump.**

**`tv_samsung` is subtracted because the bot cannot wait for its URLs.** Its formats
carry `available_at`, the end of YouTube's pre-roll ad window, and the URL answers 403
until then. Only yt-dlp's own downloader sleeps for it (`downloader/common.py`). The bot
hands the URL to the pre-play probe and to ffmpeg at once, so a `tv_samsung` serve probes
DEAD and the song fails. Measured 2026-11-29 on a made-for-kids track: `tv_samsung`'s 251
answered 403 at once and 206 after the ~3.6 s window. As upstream's first default client
it would have served nearly every song. Honouring `available_at` before the probe and
before ffmpeg would lift the subtraction, and would open the age-gated rung below.

`visionos` carries playback: no PO token, no JS player, audio-only https (251/opus).
The fallbacks are yt-dlp's own, appended per video from what `visionos` answered:

- **Made for kids.** `visionos` answers `UNPLAYABLE` ("This video is not available") and
  the watch page says "made for kids". yt-dlp then appends `web_embedded` if a JS
  runtime is available and, signed out, `ios_producer`. On the 2026-11-29 track,
  `ios_producer` served 140 (AAC) that answered 206 at once. `web_embedded` held a
  single ciphered https format (itag 18) behind its own 6 s ad window.
- **Age-gated.** yt-dlp appends `web_embedded`, which refuses a non-embeddable gated
  video outright. An embeddable one it serves only as muxed itag 18 behind the same kind
  of ad window: on `HtVdAasjOgU` (2026-11-29) the URL answered 403 at once and 206 after
  ~5 s. The probe calls it DEAD, so an age-gated video does not play.

Two dependencies exist only for `web_embedded`. Deno plus yt-dlp-ejs solve its JS
challenges: yt-dlp appends it only when a runtime is present, and its ciphered URLs are
unusable without a solve. The bgutil sidecar mints the GVS PO token its https formats
require. `just pins` asserts the plugin pin in `pyproject.toml` against the sidecar image
tag in `docker-compose.yml`. **A failed solve is silent for a video `visionos` serves and
fatal for one it refuses.** yt-dlp then reports the first client's playability reason,
so a `[jsc] Error solving` warning ahead of an extraction `ERROR` points at the solver,
not at the video.

The degradation ladder, rung by rung:

- `visionos` healthy → audio-only 251/opus.
- `visionos` refuses a made-for-kids video → `ios_producer` or `web_embedded`.
- `visionos` refuses an embeddable age-gated video → `web_embedded`'s itag 18, which
  probes DEAD inside its ad window, so the song fails.
- `visionos` out for every video → nothing in `default` is left, so YouTube playback is
  down until upstream moves its default or the bot honours `available_at`.
- Sidecar down → `web_embedded`'s https formats are withheld.
- Deno broken → yt-dlp never appends `web_embedded`.

`_record_serving_format` warns once per format when a serve degrades to muxed or HLS.
Those warnings and yt-dlp's own are the early-warning system for YouTube-side changes;
watch them after any yt-dlp bump.

Two facts that constrain deployment rather than extraction: YouTube signs `ip` inside
the `sparams` HMAC of every stream URL, so a URL is bound to the host that extracted
it and can never be replayed from another machine — relevant to any multi-host or
sharded deployment. And `fetch_pot=auto` consults the sidecar only when a selected
format requires a token, so it costs nothing while `visionos` is healthy; YouTube's
PO-Token guide lists HLS as exempt "currently", which is why the sidecar is
provisioned ahead of enforcement rather than after it.

### Spotify playlist paging

`playlist()` follows the API's `next` cursor to the end. That turns one request per playlist into up to a hundred, so three things bound what it can cost.

**The walk is bounded twice.** `_PLAYLIST_PAGE_TIMEOUT_SECS` (20 s) covers one request, which is the thing that can hang — `_HTTP_TIMEOUT` does not reach a page spending three 429 retries at up to `_MAX_RETRY_AFTER_SECS` each. Neither bound is allowed to cut a 429 sleep short: the walk hands `http_call` the earlier of the two as a `deadline`, and a retry that would sleep past it raises `SpotifyRateLimitError` at once. Expired, either bound would raise `SpotifyPlaylistTooSlowError`, whose advice for a stalled page is to try again — the one thing a rate limit must never be answered with, since the retry re-sends every request that earned the 429. `_PLAYLIST_WALK_TIMEOUT_SECS` (120 s) covers the whole walk and is sized against the WORK: `_MAX_PLAYLIST_PAGES` is derived from Spotify's own 10,000-item ceiling, so the budget allows ~1.2 s a page where a healthy call is ~0.2 s. A single bound could not tell a stalled request from a large playlist, and only one of those is worth retrying — `SpotifyPlaylistTooSlowError.whole_walk` is which deadline expired.

**The pages are issued sequentially, and that is a choice.** `total` is known after page 1, so pages 2..N could go out together. They do not: a walk already meets Spotify's per-application rate limiter a hundred times more often than a track lookup did, and the 120 s budget absorbs about one fully-retried page. Concurrency would spend exactly the thing that is scarce. If this ever needs to be faster, raise the budget before adding parallelism.

**Two process-wide bounds, not per guild**, because the limiter is per application. `_playlist_slot()` (2, rebuilt per event loop) caps concurrent walks, and the wait for it is bounded by `PLAY_RESOLVE_WAIT_SECS` — the walk budget starts only once the slot is held, so without that bound a small playlist behind two 10,000-track walks waits minutes having sent nothing, and it answers `SpotifyBusyError` instead. `_INFLIGHT_PLAYLISTS` single-flights on the cache key, so N users pasting one link is one walk rather than N identical hundred-request ones. `PLAY_RESOLVE_CONCURRENCY` covers neither — it guards yt-dlp workers, and a Spotify walk holds none. The slot is taken INSIDE the single flight, around the requests alone, for the reason `_extract_once` takes its pool slot there: a joiner issues no request and must not queue for a slot it will not use.

**The walk belongs to no caller.** Every caller awaiting it — the one that started it and every joiner — subscribes to `_PLAYLIST_SUBSCRIBERS` under the cache key for as long as it waits, and each page's report goes to all of them, so a second guild's card moves with the walk it joined. The cache write is the job's own, after the walk: a caller cancelled mid-walk (a `-stop`) neither takes the walk from the others, which await it through `asyncio.shield`, nor throws away a hundred requests nobody is left to cache.

**A refusal is not a credential failure.** Spotify limits what a Development Mode app may read and can refuse it another user's playlist tracks while the credentials work. `http_call` raises `SpotifyAuthError` for any 401 or 403 because `validate()` relies on that, so the walk maps a 403 — and a page arriving with no `items` key at all — to `SpotifyPlaylistForbiddenError`, logs the playlist once at ERROR, and leaves `SpotifyStatus` alone. A 401 stays a credential failure. Tokens are refreshed `_TOKEN_EXPIRY_MARGIN_SECS` (60 s) before Spotify's own expiry, since the expiry is checked once before a retry loop that can sleep 30 s.

**An album is the same walk with three differences.** `Spotify.album` returns the playlist's `SpotifyPlaylist` plus the album's artists and cover, and takes the playlist's path from `queue_source` on. Page 1 rides `GET /v1/albums/{id}`, which carries the identity and the first tracks page, so a one-page album is one request and takes no walk slot, exactly as a track link takes none. Pages 2+ follow the `next` cursor inside a `_playlist_slot()` slot: the walk budget restarts once the slot is held, and the cache is read again first, so a walk that finished during the wait answers this one. N pastes of one album walk it once through `_INFLIGHT_PLAYLISTS`, as a playlist's do. The page cap is the album's own size, `ceil(total / page-1 stride) + 2`, and a cursor naming the page it came from ends the walk; an album is cached only on `walked == total` with at least one title, because an album never changes and a repeating cursor overshoots any `>=`. A 403 maps to the same `SpotifyPlaylistForbiddenError`, worded for an album.

**A short walk is never silent.** The walk is meant to end by exhausting `next`; the page cap, a repeating cursor and a refused off-origin cursor all end it early. `walked` is compared against the API's `total` and a shortfall logs and marks the span — silent truncation at 100 tracks is the bug this pager exists to remove, so it must not come back as silent truncation at 10,000. A short walk is also not cached: every later paste would be answered with the partial list, and a hit logs nothing. `walked` counts items, so a playlist holding removed or nameless tracks still completes. The shortfall reaches the channel too: both walks set `SpotifyPlaylist.short`, and the queued card and the `--now` path put a notice above what they send, since the card's count is what was queued and not what the link holds.

**The name is a request of its own.** `v1/playlists/{id}/tracks` does not carry the playlist's name, so after the walk, still inside its slot, `_playlist_name` sends one `GET v1/playlists/{id}?fields=name`, bounded by `_PLAYLIST_PAGE_TIMEOUT_SECS`. Folding the name into page 1 — fetching `v1/playlists/{id}` with a nested `tracks(...)` mask — does not work: the `tracks.next` cursor Spotify returns then carries that request's `fields=name,tracks(...)`, and page 2 fetched from it comes back as `{}`, which this walk reads as a refused playlist. The name only decorates the confirmation, so any failure there returns `None` and never fails the walk. The walk's own mask adds `duration_ms`, which costs no extra request: the result sums the kept tracks' milliseconds and divides once, and marks the total `duration_partial` when a kept track carried none. `unavailable` counts items walked and not kept.

### Progress out of a yt-dlp worker

A YouTube playlist resolve is one `extract_info` call in a pool worker that returns once, after every continuation page has been fetched. The queue-progress card needs increments before then, so there is a second worker queue beside the log one.

**`lazy_playlist: True` is what makes the hook a stream rather than a burst.** Without it `YoutubeDL.py:2100` runs `entries = resolved_entries = list(entries)` — every continuation page fetched — before the per-entry loop at `:2144` begins, so the loop is pure CPU and the hook fires in one ~50 ms burst after the 29 s of network is over. A bar driven from that sits at 0 for the whole fetch and then jumps to 100 % in one tick, which is the failure the card exists to avoid. Under `lazy` the loop iterates the live generator and drives the fetches itself. It also removes a second call site: `utils/_utils.py:2491` is gated on `not lazy_playlist`, so the callback goes from 2N+1 calls per playlist to N+1 (measured: 9 calls for 4 entries without it, 5 with).

**The hook is `match_filter`, and it MUST return `None` on every path.** `_match_entry` tests `if reason is not None` (`YoutubeDL.py:1664`), so any other value — `""` and `0` included — silently drops that entry: measured on a 4-entry playlist, `return ""` kept 0 of 4 while the command still reported success, and `return 0` raises a bare `TypeError` at `:1666` that is not a `YoutubeDLError` and so is never classified. Worse, `match_filter` is also called once at `:2088` with the playlist infodict, where a non-`None` return makes `__process_playlist` return with the *entire playlist* gone. So `_count_entry` has exactly one unconditional `return None` and no conditional return paths, and its tests assert `is None` — `assert not ret` passes while every song is gone.

**The index is the progress value.** Of the three sites `_match_entry` is reachable from, only `:2161` carries `playlist_index`, so reading it rather than counting calls is what stops a naive counter reporting 3,343/1,671. The `:2088` call has no index and carries `playlist_count`, which `_tab.py:793` read off page 1 — that is the first message and the only way the total reaches the parent before the walk ends.

**Everything the callback does is wrapped, and the wrap logs.** yt-dlp does not wrap `match_filter`, so a `queue.Full`, a closed queue or a `BrokenPipeError` would escape `extract_info` as a `RemoteCallError` and tell the user the playlist could not be fetched. The opposite failure is silent: `YoutubeDL.py:1625-1628` catches a `TypeError` from the callback and substitutes `None` "for backward compatibility", so a signature mismatch or a bad argument vanishes into a card that never moves. Hence the warning.

**Messages are absolute, never deltas.** The parent takes `max()`, so a dropped message self-corrects on the next one and a `BrokenProcessPool` heal — which re-runs the extraction from entry 0 — is idempotent rather than reporting 2×N. Entries are coalesced one message per 25 in the worker; the bar has ten cells, so at 1,671 tracks one cell is 167 entries.

**The queue is bounded, drained on a thread, and stopped after the workers are gone.** `multiprocessing.Queue()` defaults to `maxsize=0`, which sizes its semaphore at `SEM_VALUE_MAX` (32,767): 30,000 `put_nowait` calls raised no `Full` at all, so the drop-on-full this design relies on would never happen and the worker would buffer without bound instead. The parent drains on a thread like the log `QueueListener` — `get_nowait` measured at 38.4 µs/op and a playlist's messages arrive in a burst, which on the event loop delays every other guild's Now Playing edit and the playback loop's song handoff. Two shutdown rules are load-bearing, both the reverse of the tempting order: the worker calls `cancel_join_thread()` (at worker exit `Queue._finalize_join` joins the feeder thread, which is blocked in `send_bytes` once the parent stops reading, so the worker cannot exit and shutdown burns its full 10 s timeout), and the drain stops **after** the join rather than before. Stopping is a flag the drain polls, not a sentinel message: after `terminate_workers()` the queue's `_wlock` is a POSIX semaphore a worker SIGTERMed mid-write never released.

**Progress is keyed on the extraction, not the requester.** `_extract_once` single-flights on the URL, so the second caller of one playlist issues no `ExtractRequest` and would otherwise watch a frozen card beside a moving one. `_PROGRESS_SUBSCRIBERS` maps the inflight key to every callback watching it. A message from a superseded extraction of the same playlist can still arrive; counts are absolute and readers take `max()`, so the worst it does is run the bar slightly ahead.

**`process=False` was considered and rejected.** It returns the extractor's raw `ie_result` (`YoutubeDL.py:1886-1890`), whose `entries` is a live generator the worker could iterate with no `match_filter` at all — and therefore none of the drop-an-entry failure mode above. The reason it loses is blast radius: the worker would have to reproduce what `__process_playlist` does (the `orderedSet` dedup at `:2093`, `playlist_items` selection, null handling, the per-entry normalisation that fills `thumbnail` and `duration`) and would return a differently shaped dict, so `_playlist_tracks`, the `ytdl:playlist:` cache format and the error classification would all need re-verifying against a shape no test in this repo can produce — the suite's autouse fixture runs extraction on a thread pool and never calls yt-dlp for real. `match_filter` changes nothing about what `extract_info` returns; its one new failure mode is a return value, which an unconditional `return None` and a test asserting `is None` close completely.

**What the suite cannot see, and why.** `[tool.coverage.run]` is `branch = true` with `source = ["src"]` and no `concurrency = "multiprocessing"`, so lines executed in a worker earn zero coverage. The autouse `use_thread_ytdlp_pool` fixture supplies its own `executor_factory`, so `_worker_init` never runs and **nothing is pickled** — an unpicklable callback would pass `just check` and break only inside a container, which is why `_count_entry` is module-level with the request id bound by `functools.partial`, and why one test pickles that partial directly. "Extracted count == input count" needs yt-dlp's real `_match_entry` loop and has no offline form; the callable is covered directly for every entry shape, and one real round trip through the progress queue sits beside `tests/test_ytdlp_pool.py`'s spawned-worker tests.

### Stream-retry ladder

One extraction already contains every URL the bot could want, so the recovery rule is
**retry sideways before retrying in place**: the next audio format under the same
extraction, not the same format under a fresh one.

The ladder is mined in the worker (`_mine_audio_candidates`), because `_slim_info`
drops `formats` and after that the alternative URLs are gone from the process. It keeps
the top `_STREAM_CANDIDATES` (3) audio-only formats, best first, with candidate 0 being
the format yt-dlp itself selected — so "candidate 0" and "the URL the probe already
validated" are the same thing, an identity `_probe_candidate_ladder` then maintains by
rewriting the ladder on **every** promotion (see below). Three filters are load-bearing
rather than cosmetic: storyboards also carry `vcodec: none` (the `acodec` test is what
removes them, and yt-dlp writes the string `"none"` there, not `None`), and `-drc`
variants and foreign-language dubs would make a fallback quietly change what the song
*sounds* like. yt-dlp scores the `-drc` rungs `quality − 0.5`
(`extractor/youtube/_video.py`, the DRC branch of the format loop), so `bestaudio` never
selects one and the filter here is the fallback path's half of the same rule. A muxed selection gets a one-rung ladder — itself — since that rung
already means the audio-only path is degraded, and walking sideways across muxed
formats is not a recovery worth having.

The ladder rides the existing `ytdl:stream:{webpage_url}` entry (1.28 KB/rung
measured, URL-dominated — which roughly doubles the entry, and slightly more than
doubles its resident cost, since the result lands just past jemalloc's 8192 size
class). That key is TTL'd and evictable, so it carries none of the
non-evictable-key obligations in [`volatile-lru` eviction policy](#volatile-lru-eviction-policy).
Entries written before the ladder existed parse as a one-rung ladder, so wire-compat
needs no version field.

At probe time `_probe_candidate_ladder` walks it and **promotes the winner wholesale** —
URL plus format shape — so `_record_serving_format`, the source's `abr`/`asr`/`acodec`
and every span attribute describe what is really playing rather than what was
originally selected. Two consequences follow, and both are behavior rather than
bookkeeping:

- **A promotion rewrites the cache entry**, with the dead rungs ahead of the winner
  pruned. Left alone, a cached ladder whose head is dead re-probes that same dead URL
  on every play until the TTL lapses, re-diagnosing a failure it already knows. The
  rewrite is unconditional rather than gated on a non-zero index: `deprioritize`
  reorders the walk, so a winner can land at index 0 while still differing from the
  entry's stored head — and a retry always re-caches (it invalidates first, so its
  resolve is a fresh extraction), which would otherwise persist a ladder headed by the
  very format that just failed and discard everything the retry learned.
- **Re-extraction is the last resort, not the first.** A fallback probe costs ~100 ms
  against a 3–5 s extraction that would re-select the *same* format anyway — which
  cures a stale URL but does nothing against format-level enforcement (the yt-dlp#16150
  shape, where the format dies again immediately under a fresh signature). Only when
  every rung is dead is the song re-extracted and its new ladder walked, up to
  `_MAX_STREAM_EXTRACTIONS` times ([yt-dlp Pipeline](#yt-dlp-pipeline)).

The walk shares two things with the rest of the resolve. A freshly extracted info-dict
is copied before it is walked: `_extract_once` hands every joiner the same dict, and a
promotion rewrites the one it is given. And the `probed_at` shortcut (see
[Warming the stream cache](#warming-the-stream-cache)) is not taken for a format in
`failed_format_ids`, so a retry whose entry was re-warmed in the meantime still walks
past the format that burned.

Prefetch deliberately probes only the head: walking all three per song would tax every
play for the rare failure.

**The second failure window is playback time.** A URL revoked in the seconds between
the probe and ffmpeg's first read reaches the loop as `stream_failed` — zero frames plus
an ffmpeg error. That song now gets `_STREAM_PLAY_ATTEMPTS` (3) plays in total:
`_retry_failed_stream` re-queues it at the front carrying the attempt it spent and the
format that burned, and the fresh resolve deprioritizes that format. Deprioritizes, not
skips — a single-format video would otherwise have nothing left to try, and the common
cause here (revocation, not enforcement) is cured by a fresh URL for the same format.

Three placements inside that iteration are load-bearing:

- **The decision, and `_neutralize_prefetch()`, run where `stream_failed` is computed**,
  not beside the requeue at the iteration tail. By the tail the loop has claimed
  `_prefetch_task` into a local, so a neutralize there reads `None`, no-ops, and the
  already-resolved next song plays *instead of* the retry — exactly the failure that
  call exists to prevent. The requeue itself goes through `queue_put_next`, which hands
  back any claim a command (`-shuffle`, `-remove`, `-restart`) opened in the slot
  between the decision and the put.
- **The history write is suppressed while a retry is pending.** A retried fragment never
  records; the terminal attempt records exactly once. Without that, a stream-failed
  resume tail writes twice — once on `heard_before`, once when the retry succeeds — and
  Postgres' `(guild_id, played_at, webpage_url)` dedup index collapses the pair while
  `guild:{id}:history`, the only list `-history` reads, keeps both.
- **The retry carries no start stamp unless audio was actually heard.** `played_at`
  means "audio started"; keeping the failed attempt's would also make `_flush_played`
  write a 0-second play if `-clear` destroyed the retry first.

`stream_attempts`/`failed_format_ids` are runtime-only — never on the Redis wire. A
crash mid-retry resets the counter, which costs a restarted bot a few more attempts at a
dead song and saves the whole `QueueEntryField`/parse-path surface. They are inherited
by `requeued_form` (a prefetched retry has not played, so its chain is live) and
deliberately **reset** by `interject()`'s resume tail (that song is producing audio,
which ends the chain, and a format blacklisted at 0:00 may be healthy again by the time
a deeply-stacked tail resolves).

Mid-song death stays out of scope for the LADDER: it produced audio and earned its history
entry, and retrying it means resuming at the death position — a different feature this
machinery makes cheap to add later. ffmpeg's own reconnect is the first line of defence and
recovers the transient case before the loop hears about it
([Mid-song reconnects](#mid-song-reconnects)).

### yt-dlp process boundary

Four things cross into the worker processes, each with its own contract:

- **The request** — frozen, slotted and `kw_only`, so a call site names every field.
- **The callable** — pickled by qualified name, so it must stay module-level and be
  resolved per call. Capturing it would silently defeat every
  `patch("src.youtube._ytdlp_extract")` in the suite.
- **The result** — `_slim_info` is what makes it picklable at all; a raw
  `process=True` info dict carries live objects and commonly 100 KB–1 MB nobody reads.
  It is also the last point at which the *whole* format ladder exists, which is why the
  fallback audio URLs are mined into `audio_candidates` here rather than anywhere the
  parent could do it (see [Stream-retry ladder](#stream-retry-ladder)).
- **The exception** — flattened in the worker by `_classify_ytdlp_error`, where the
  structure still exists (yt-dlp's own exceptions carry live tracebacks and cannot
  cross). **Every field of the flattened error needs a default**: a required
  positional pickles fine and fails on *unpickling* in the parent's result thread,
  which bricks the pool permanently.

### Stream probe session

`_probe_stream_url` runs before every song and holds one process-wide
`ClientSession`. What that buys is narrower than it looks, and the two properties
below are the reason the shape is what it is. The ranged loudness scan
([Loudness normalization](#loudness-normalization)) borrows the session for the cookie
jar below; its requests read their bodies and pass `ClientTimeout(total=None)`, since
the scan's own timeout bounds them and the 5 s backstop would cut a long fetch short.

**It does not pool connections, and cannot.** The probe passes `read_bufsize=0` and
calls `response.close()` on an unread body, because a revoked URL still answers 206
to a ranged GET and googlevideo rejects HEAD — so only a plain GET's status line is
trustworthy, and the body must not be read. `ClientResponse.close()` routes to
`connector._release(should_close=True)`, which destroys the socket; `release()` would
not help either, since an unread payload never reaches EOF and `should_close` is True
regardless. Measured, 5 probes against one host: `read_bufsize=0` + `close()` opens 5
connections, `read_bufsize=0` + `release()` opens 5, a full body read opens 1. Over
300 sequential probes the pool holds `acquired=0, pooled=0`.

So the saving is the connector and SSL-context construction — **0.062 ms against a
~137 ms probe**, and an interleaved paired A/B over 40 real-HTTPS probes puts the
shared session at 135.27 ms against a per-call session's 134.26 ms: a paired delta of
−1.01 ms ± 14.34 ms, faster in 19 of 40 pairs. Treat this as an idiom fix, not a
throughput one, and do not restore the handshake claim a comment here once carried.
The residual real benefit is the connector's 10 s `ttl_dns_cache`, which helps inside
one resolve and not across songs.

**The timeout is per request.** Each probe passes
`ClientTimeout(total=config.stream_probe_timeout_secs())`, which replaces the session's
timeout wholesale, so a bot-setting change reaches the next probe without rebuilding the
session. The session keeps `config.STREAM_PROBE_TIMEOUT_MAX_SECS` (5 s, the chat maximum)
as a backstop for any request that passes none: with no session timeout aiohttp would wait
its 300 s default.

**`DummyCookieJar` is load-bearing.** A default `CookieJar` would be process-wide and
attacker-writable: `parse_url` hands any http(s) host it does not special-case to
yt-dlp, whose generic extractor returns the input URL for the probe to fetch, so one
`-play` reaches this session with a host the user chose. aiohttp applies no public-suffix check, so a
`Domain=com` cookie set by that host is replayed to `googlevideo.com` — and enough
cookie bytes turns every probe into an HTTP 400, which maps to `DEAD`, deletes the
cache entry and burns every re-extraction, for every guild, until restart. Nothing
recovers from it: `probe_path_looks_broken()` watches `UNCONFIRMED` streaks, and a
`DEAD` verdict resets that counter. A per-call session was immune only because its
jar died with it.

### Fetch-host policy

`parse_url` special-cases YouTube, Spotify and SoundCloud and hands any other http(s) link to yt-dlp, whose generic extractor fetches it and reads media out of the response. So a link is fetched from wherever the bot runs, by whoever typed it. The policy: the bot connects only to globally routable unicast addresses. `is_public_address` is `is_global` and not multicast, with a NAT64 address judged by the IPv4 address it carries (`is_global` calls all of `64:ff9b::/96` global). It is enforced in two places, which see different traffic:

| Where | Sees | A refusal becomes |
|---|---|---|
| Each extraction worker: `install_resolver_guard`, run by `_worker_init` because the pool is built with `guard_hosts=True` | every connection yt-dlp opens: the pasted link, each extractor's requests, every redirect it follows | a `BlockedHostError` inside yt-dlp's error; `_classify_ytdlp_error` sets `ExtractionError.blocked_host`, and the user reads `hostguard.REFUSAL`, which names no address |
| The parent's probe session: `GuardedConnector` | the media URL, and every redirect it answers with; the same session fetches a long googlevideo file's loudness-scan ranges | `StreamProbe.DEAD`: the ladder walks past it and ffmpeg never opens it |

The parent does not check the pasted link: the worker refuses it at its first connection.

**Why the worker guard wraps `socket.getaddrinfo`.** urllib, requests and websockets, the backends yt-dlp has here, all resolve through it (yt-dlp's own `create_connection` calls it), so one wrapper covers every extractor and every redirect without seeing the hop. The check runs on the addresses this call returns, which are the addresses the connection then dials, so no second lookup can answer differently. Every address must be public: one private answer refuses the host. curl_cffi, a yt-dlp extra, resolves inside libcurl and would get past the guard; a test fails if it becomes importable.

**Why the parent guard is a connector.** aiohttp follows redirects itself, so a check on the URL passed in sees only the first hop. `GuardedConnector` overrides `TCPConnector._resolve_host`, which every request and every hop passes through. A custom resolver would not do: aiohttp answers an IP literal inside `_resolve_host` without calling its resolver. Two more URLs are DEAD rather than UNCONFIRMED, because an UNCONFIRMED fresh URL is played: one that is not http(s), since ffmpeg opens `file:` and `concat:` on the bot's own host, and one aiohttp will not parse, such as the legacy numeric host `127.1`, which ffmpeg's resolver reads as 127.0.0.1. A refusal leaves the UNCONFIRMED streak alone: it is a verdict on the URL, not on the probe path.

**What is exempt.** `HOSTGUARD_ALLOW_HOSTS`, the endpoints the operator names, in both guards. The PO-token sidecar (`config.POT_PROVIDER_URL`, loopback by design) in the workers only, where yt-dlp calls it: it mints tokens and is never a media source, so the parent refuses a media URL naming it. Every key is `(host, port)`: exempting a host alone would let through every private link naming that host on another port.

**What it does not cover.**

- **ffmpeg resolves and connects on its own.** It opens only a URL the probe did not refuse, but a server can redirect ffmpeg's request somewhere other than it redirected the probe, and a domain whose DNS answers differently each time (rebinding) can resolve publicly for the probe and privately for ffmpeg. Such a request is blind: what comes back is decoded as audio, never shown as text.
- **A proxy.** yt-dlp honours `HTTP_PROXY`, and through a proxy the worker guard sees only the proxy's address. A proxy on the operator's own network needs an `HOSTGUARD_ALLOW_HOSTS` entry, and it resolves the targets itself.
- **The chart pool** installs no guard (`guard_hosts=False`): it opens no sockets.

### Voice teardown

`cleanup()` is an unconditional teardown, so its disconnect is forced whenever Discord
still has the bot in a channel. `VoiceClient.disconnect` defaults to `force=False` and
hands the flag to the state machine below, where an unforced disconnect short of
`ConnectionFlowState.connected` is silently a no-op:

```python
# discord/voice_state.py — VoiceConnectionState
async def disconnect(
    self, *, force: bool = True, cleanup: bool = True, wait: bool = False
):
    if not force and not self.is_connected():  # is_connected() is `state is connected`
        return
```

`_voice_disconnect()` sits past that return, and it is the only caller of
`change_voice_state(channel=None)` — the only thing that tells Discord the bot left.
Its own caller, `VoiceClient.disconnect`, does **not** sit past it: it runs
`self.cleanup()` either way, unregistering the client from
`ConnectionState._voice_clients`. So a `force=False` disconnect on a handshake that
never reached `connected` splits the two views — no voice client locally, still in the
channel Discord-side — and nothing afterwards can close the gap, because the object
that would have sent the clear is gone.

**A cancelled cold-start join is how a handshake gets there.** `-play` runs the join
concurrently with the resolve and cancels it when the resolve raises
(`_resolve_and_place`'s `except BaseException`). discord.py's `_wrap_connect` catches
that `CancelledError` and calls `soft_disconnect()`, which closes the websocket and
parks the state at `got_both_voice_updates` without sending the clear — it leaves that
to the abandon path.

The next `-play` then cannot join at all: it sends an op 4 naming the channel the bot
is already in, Discord has no state change to report, no `VOICE_SERVER_UPDATE` arrives,
and `_inner_connect` waits out the whole `channel.connect(timeout=10.0)`. The stall a
user sees is twice that. `_wrap_connect` force-disconnects and unregisters the client,
then `abc.connect` force-disconnects again with `wait=True`, and the `channel=None`
confirmation that second wait blocks on can no longer be routed to a client that is no
longer registered — so it also runs to its timeout. The play lands as
`play.dropped_by = join_failed`.

**The force is conditional, on `discord_holds_voice_state(guild)`.** Forcing costs a
wait: `VoiceClient.disconnect` pins `wait=True`, and the state machine blocks on the
`channel=None` VOICE_STATE_UPDATE for the whole of `VoiceConnectionState.timeout` —
10s once a connect has run, 30s before one — then unregisters the client. With a voice
state to clear that confirmation arrives in a gateway round trip. With none it never
comes, because Discord has nothing to report, and `soft_disconnect` cannot tell the two
apart: its `with_state` defaults to `got_both_voice_updates` whatever the handshake
actually reached, so the state is no evidence. The bot member's own voice state is,
which is what the predicate reads.

That wait is not free to get wrong. `cleanup()` pops the guild out of `mps` before any
of this, so for its whole duration the guild has a registered-but-dead voice client and
no player — and a `-play` landing there reads
`cold_start = not ctx.voice_client or in_flight_join` as False (the teardown has
already cancelled the join), takes the warm path, never joins, and hands its song to a
loop whose `vc.play()` raises. With the force off the disconnect returns at once; the
forced case costs one gateway round trip.

**`leave_voice` caps the wait at `VOICE_CLEAR_WAIT_SECS` (3s)**, so a voice state that
is stale — the member mirror says the bot is in a channel Discord no longer has it in —
cannot hold that window open for the 10s or 30s above. Every disconnect `-join` and
`cleanup()` make goes through it. The cap lands inside discord.py's wait, which
swallows the cancellation and still runs `voice_client.cleanup()`, so the client is
unregistered either way. The price is the race that wait exists for: a confirmation
arriving after the cap reaches whichever client the guild registers next, and
discord.py reads an unexpected `channel=None` update as an external disconnect.

**The predicate has one blind window, and the join closes it.** Between the join's op 4
and Discord's `VOICE_STATE_UPDATE` (about one round trip) the bot member has no voice
state yet, so a teardown cancelling the join there would disconnect unforced, send no
clear, and unregister the client — the leak, with nothing left to reconcile it. The
join's own cancellation path is the one place that knows the connect started: when
`channel.connect` raises `CancelledError`, `-join` forces the clear through
`leave_voice` before re-raising. A cancel that lands before the connector's first step
has sent nothing, and its forced clear goes unanswered until the cap.

**The teardown also cancels the guild's cold join**, through
`PlayRegistry.cancel_join`. A join left running outlives the teardown that was supposed
to end it: `_voice_connect()` sends op 4 naming the channel `cleanup()` has just
cleared, so the bot rejoins a session already declared over and after
`clear_connection()` fired. Worse, that connector's own timeout ends in
`voice_client.cleanup()` → `ConnectionState._remove_voice_client(guild_id)`, which is
`self._voice_clients.pop(guild_id, None)` — no identity check. A `-play` that registered
a fresh, connected client in the meantime loses it to that pop, which is the same
bot-gone-locally/still-in-channel split described above. The cancel runs first, awaited
on `cleanup()`'s own task rather than inside the gather of the other cancels, and never
cancels the task that called it — a check that reads `current_task()`, which inside
`asyncio.gather` is the gather's child. The join task runs a whole command, so an
exception other than `CancelledError` on its way out is logged and the teardown carries
on, as it does for any of the gathered cancels (`return_exceptions=True`): the
disconnect and `clear_connection()` are what end the session. The await itself is
bounded by what the join's cancellation path awaits — discord.py's `soft_disconnect`,
whose websocket close aiohttp times out, and the capped `leave_voice` above. A `-play` waiting on the cancelled join gets
the cancellation out of its `asyncio.shield`; it tells that apart from its own by
`cancelling()`, and reports the drop (``-stop` ran while it was resolving``) instead of
letting the error reach discord.py's dispatcher, which would discard it silently.

**Reading it from the logs:** `_voice_disconnect()` logs `The voice handshake is being
terminated for Channel ID …` at INFO every time it sends the clear, so that line's
ABSENCE around an abandoned join is the leak itself. `soft_disconnect` logs at DEBUG
and says nothing at the deployed level. A timed-out bot member looks similar from
chat and is not this: that one carries 50013 on every send.

### Queue invariant

The invariants the code cites by number:

| | |
|---|---|
| **I1** | `0 ≤ _cursor ≤ len(_items)` |
| **I2** | `_items[:_cursor]` are claimed-but-unsettled; `_items[_cursor:]` are pending |
| **I3** | `_wake.is_set()` iff `_cursor < len(_items)` — `_sync_wake()` is its only writer |
| **I4** | the Redis list equals the `is_persisted()` subset of `_items`, in order |
| **I5** | settles are FIFO — the released item is always index 0 |
| **I6** | in-flight items are a **prefix**, because Redis retires them by LPOP |

**`clear()` returns the claimed prefix too.** It feeds `MusicPlayer._flush_played`, so a parked
interjection tail earns its `play_history` row only because the return covers `_items` entire and
not just what was pending. Return the pending slice instead and that row goes with no error and
no log line.

**`clear()` resets `_cursor` as well as the deque, and that is not bookkeeping.** A cursor
outliving the items it indexed makes `qsize()` return negative, `empty()` lie, and the next
`try_release()` pop an empty deque. The loop's own path there is safe twice over: the bumped
`_generation` makes `commit_dequeue()` refuse first, and the guard on `try_release()` makes
the failure path a no-op second. See [Queue Operations](#queue-operations) for the structure.

**Why `put_front`'s in-flight branch is not dead code.** `MusicPlayer.interject()`
neutralizes the prefetch before calling `GuildQueue.put_front()`, which normally means
no dequeued-but-uncommitted head exists. `interject_resolved` (`src/play_pipeline.py`)
reaches it anyway: when the song ended first, `interject()` returns no outcome and it
falls back to `queue_put_next()`. That gives back a prefetch's claim, but not the loop's
own on a song it has dequeued and is still opening. `put_front` must then rebuild the
Redis mirror rather than LPUSH, because the in-flight item's entry is still at the list
head awaiting a commit-time LPOP. Delete the branch as "unreachable" and that path
silently eats the new head.

### One queue item

Every item in a `GuildQueue` is a `QueueObject`, whether or not it has resolved. A track
queued from a Spotify playlist arrives with `search` set to its `ytsearch:` term,
`webpage_url` the track's own Spotify page and `title` the walk row's name — both empty
when the walk sent no rows, and every renderer then falls back to the term.
`MusicPlayer._resolve_source` returns that item with what yt-dlp found written over its
display fields and `search` cleared, which is what makes it playable; the queued original
stays the deque's claimed head, and `_prefetched_head` pairs it with the copy so the cards
can show the resolved song.
`QueueObject.unresolved` is the one test for "not yet playable", and the
places that care are few: the resolve, the stream warm, the queue card's
*resolving…* row, and `_to_entry`.

One type for both roles means every field the ask carries exists once, the requester
included: `_searches_for` puts the requester object on each item it mints, so nothing is
looked up at dequeue. Restoring an entry is where an id becomes a user again — guild
member, else the bot's user cache (a member who left keeps their plays), else the
fallback requester, else the entry is dropped.

**At rest there is one shape too.** `_to_entry` writes every item as a `SongQueueEntry`
— `"qobj"` on the wire — whether or not it has resolved; an unresolved one carries its
term as `ytsearch`, written only when non-empty, so a resolved entry's bytes are
unchanged, and `_rehydrate` restores such an entry as an item that still cannot stream.
The **rollback floor is 2.53.7**, the build that first read `search` back: an earlier one
parses the new entry into a `SongQueueEntry` with none, rehydrates an item that looks
resolved with an empty `webpage_url`, and tries to stream it.
`read_queue_entry` reads that one shape, and only that one: an entry whose `"type"` is
not `"qobj"` — the retired `"ytsource"` among them, whatever display fields it carries —
or missing `webpage_url`, `title` or `requester_id`, is dropped, which leaves the deque
shorter than the Redis list until the next mirror rebuild. It logs nothing itself: a
straggler collection is one unreadable entry per track, so `get_playback_snapshot`
reports them once, naming the guild, the count and the distinct shapes it met, and
`restore_entries` carries the count onto its own line. The parked-song blob reads
through it too, and `_parked_song` logs the one warning.

`slots=True` is what keeps the merge cheap rather than free. By `sys.getsizeof` on this
interpreter a 21-field `QueueObject` is **200 B**, against **344 B** for the same instance
carrying a `__dict__` (the object plus its dict). Over 10,000 unresolved collection tracks
built with distinct titles, terms and positions, an item is **about 0.5 KB resident**
(`tracemalloc`; 464–483 B measured, the swing being the lengths of the title and the
term). The ask-time analytics are two fields of the item; the card a resume
tail carries is one `NpCard` slot, a 64 B object that exists only on a tail. Keep the
class off `asdict`/`vars` and off any pickle path.

### The ask a playing song holds

`YTDL` holds the `QueueObject` it was built from (`song.queued`) rather than copying its
fields. Read-only properties alias the ask — `requester`, `user_input`, `persisted`, the
interjection flags, `queued_at`/`queue_position`, `query_source`, `np_card` — so a
playing song's ask is spelled the way a queued item's is.

Three sites turn a playing song back into a queue entry, each a `replace(song.queued, …)`:
`MusicPlayer.requeued_form` (a completed prefetch going back on the queue),
`interject()`'s resume tail, and `commands/restart.py`'s copy. What they name is what they
deliberately do not carry: the fields the resolve learned (`webpage_url`, `title`,
`duration`, `uploader`, `thumbnail`, and `ts` under its boundary name `start_offset`), and,
for an entry that is new rather than the same play continuing, the state it must not
inherit — a resume tail and a restart are both put on the list in their own right and host
their own card, and a restart starts from the top. A field added to `QueueObject` crosses
into playback and back with no edit at any of the three.

`played_at` is the one ask field a playing song writes: the loop stamps it at `vc.play()`
and the setter replaces the entry the source holds with a stamped copy. The object the
song was built from is not written, so a prefetched song's entry — still queued while it
resolves, and what `-remove` and the queue mirror see — cannot be changed by the stamp;
every reader after the commit (the state hash, history, a resume tail, a requeue) takes
`song.queued`, which is the stamped entry.

Three reflective tests pin this, all against `dataclasses.fields(QueueObject)`. A new
field fails two of them rather than being noticed: `test_every_carried_field_arrives`
(test_youtube.py) fails when a playing song cannot answer a carried field, and
`test_no_field_is_lost_when_a_prefetched_song_is_requeued` (test_musicplayer.py) fails
when a requeue drops one. Each names only its own exclusions — the fields the resolve
learns, and at the playback boundary `ts` and `search` besides — so a field added later
is covered without either being edited. The third,
`test_every_field_takes_part_in_replace` (test_youtube.py), fails on a field declared
`init=False` instead: `replace()` skips one silently, so every rebuild would reset it to
its default. A per-bool parametrization sits beside the first two
(`test_each_bool_arrives_on_the_property_of_its_own_field`,
`test_each_bool_comes_back_on_the_field_it_went_out_on`): a bool has one non-default
value, so setting them all together reads back clean when two are crossed, and flipping
one at a time is what catches a property reading its neighbour's field.
`test_no_queueobject_field_is_silently_left_behind` is the identity pin under "crosses
by construction" — `song.queued is qobj`, plus the one field renamed at the boundary.

### Now Playing host invariants

**Five sends are exceptions to the host model**, for two distinct reasons. A message
an edit LOOP owns must not be the host, or the progress updater rewrites it every 3s:
that covers `-ping`, `-debug` and the queue-progress card, all three through
`dashboard.LiveMessage`, and the alone-disconnect countdown card, which runs its own
tick loop in `recovery.py`. A message we DELETE must not be the host either, or the
retraction drags the live bar onto a message that is about to vanish: that covers
`play_placement.slow_resolve_notice`. All five send plainly — `ctx.channel.send`, or
`mp.home_channel.send` for the countdown, which has no `ctx` — rather than
`MusicContext.send`, so they neither carry an NP block nor retire the current
host, which stays above them — edited invisibly — until the next ordinary `ctx.send`
adopts a new one. They also miss debug-mode decoration: the first four are handed a
pre-rendered `debug_suffix`, while the countdown card goes through `_decorate` in
recovery.py with the span held from its first frame. The countdown is the only one
that repairs the burial itself, re-hosting the block on the path where a song is
still live when it ends. That is the rule, not an exception: a card a USER asked
for is followed by their next command, whose `MusicContext.send` adopts a fresh
host; a bot-initiated card has no such follow-up, so it owes the repin. Add a sixth and it belongs in this list, in CLAUDE.md's host
section, and on whichever of the two reasons it takes.

The NP block lives in exactly one host message. `_adopt_np_host` is pointer-first: the
pointer swap is synchronous, retirement is fire-and-forget under `_np_edit_lock`.
Overlapping sends can complete out of order — channel position is send-*start* order
while adopts run in send-*return* order — so an adopt for an older message id sheds its
own block instead of becoming host.

Song end *releases* the host, leaving a completed bar as truthful history. `-stop`
*retires* it, because a bar frozen mid-song on a stopped player is misleading. A stream
that never produced audio has its block disposed of rather than finalized, since a
completed bar would be a false record.

**Interrupted fragments clean up after themselves.** Releasing rather than retiring is
right for a song that ended, but an interrupted fragment leaves a bar frozen
at its interrupt position — and a stack leaves one per interjection. So the resume tail
inherits that card as `np_card` — its ids, which are what the wire carries, plus a
runtime-only host ref — and disposes of it when the tail starts,
strictly *after* its own card is up. A tail that never starts disposes at the exit that
destroys it instead: all three queue exits — `-clear`, `-remove` and a failed dequeue —
flush the play and dispose of the card (`MusicPlayer._dispose_orphaned_cards`). Three
constraints shape this:

- **Never a re-adopt.** `_adopt_np_host` refuses a message older than the current host
  by design — the live bar belongs at the channel bottom. The stored ids exist to
  *dispose* of the old card, never to move back to it.
- **The channel id comes from the host message**, not from the persisted text-channel id,
  which `set_context` reassigns on every command and which therefore records where the
  last command ran rather than where any card was posted.
- **Capture is late-bound**, at the interrupted fragment's iteration end. Anything read
  inside `interject()` can name a message the interjection confirmation's own adopt has
  already retired.

The runtime ref is what allows full fidelity: a card hosted by a *command response* is
strip-edited back to its own embeds, which ids alone cannot reconstruct. After a restart
only the ids survive, so by-id cleanup is gated to **dedicated** cards — deleting a
non-dedicated host would destroy a user's reply. The ids are also not rewritten into the
already-serialized Redis entry, so post-crash cleanup is best-effort; both gaps leave the
pre-feature behaviour (the card simply stays) and are accepted as cosmetic.

While a guild has debug mode on, the block carries the debug footer like every other
embed — see [Debug footer seams](#debug-footer-seams).

### Debug footer seams

With debug mode on, every embed the bot sends grows a `🐞 …` footer identifying the
request (`debug_footer()`). The trace id is what makes it useful: it is already the
join key for every log line and span, so pasting one out of Discord finds the exact
request in Loki/Tempo.

"Every embed" is sent from four places, so four seams apply it — all through the one
`DebugSettings.decorate()`, which owns the enabled check, the strip fallback and the
shard and runtime figures; `debug_footer` supplies the environment itself. A seam
passes only what it alone knows: the span to name, and elapsed-ms where a command
timed something. Adding a segment reaches every embed at once:

| Seam | Covers |
|---|---|
| `MusicContext.send` (main.py) | command responses — their own `embed=`/`embeds=` kwargs; the only seam with elapsed-ms |
| `MusicPlayer._decorate_for_debug` (musicplayer.py) | the NP block, applied inside `np_embed_block()`, plus the player's own notices |
| `_decorate` (recovery.py) | the channels-deleted notice and the alone-disconnect countdown card — neither has a player to decorate it. The card passes the span captured at its first send and reuses it for every frame, so its footer names one request instead of a new trace per tick |
| `MusicBot.debug_suffix` (musicbot.py) | `-ping`, `-debug` and the queue progress card, which reply via `channel.send` and then edit, so no decoration seam reaches them. Takes `DebugSettings.footer()` — the string form, which omits the environment and the trace because both cards print those themselves |

Rules each seam encodes:

- **The block decorates at build time, not at the attach site**, so every render —
  command attach, dedicated host, periodic tick, pause debounce, song-end finalize —
  produces one, and the tick refreshes the metrics alongside the bar.
- **The environment leads the suffix**, because it says which deployment everything
  after it describes. `debug_footer` reads `config.ENVIRONMENT` itself rather than
  taking it as an argument — it is a property of the process, so a caller able to
  supply it is a caller able to name the wrong one — and reads it late, since `main()`
  may infer it from the git branch long after the module is imported. The two
  dashboards suppress it with `skip_environment`, the way they already suppress the
  trace, because both cards open their own footer with `environment: <name>`.
- **The block carries the PLAYING SONG's trace id**, captured once into
  `MusicPlayer._playback_span` when that song starts and read by both block render
  sites. Read from the ambient span instead it would alternate on a single message —
  the command's when a response attaches the block, the loop's on the next tick.
  It advances with the song rather than with the loop iteration, so a resolve that
  failed leaves the previous song's tail naming its own trace. The song-end finalize
  captures the span at spawn, beside `song`/`message`/`own_embeds` and for the same
  reason: it awaits `_np_edit_lock`, which a debounced edit can hold across a PATCH,
  so a span read at edit time can already name the song that replaced this one.
  One-shot notices carry the ambient span's id, which is that same trace when the
  player raised it.
- **A host's cached own embeds are never re-decorated.** Their elapsed-ms records the
  request that sent them, so a command response that became the host before a toggle
  keeps the footer it was sent with until a new host replaces it.
- **The dashboard suffix is constant for the life of the invocation**, and omits
  elapsed-ms for that reason: the live-dashboard driver only edits when the render
  differs, so a per-tick-varying footer would edit the board until its deadline.
- **`-debug` gates the runtime segment on `operator`.** That card withholds its
  Runtime block from a non-owner and says so in the same embed.
- **Decoration replaces rather than appends.** `play_message` is built once per song,
  decorated in place, and re-sent by `-now`, so it outlives both a re-send and a
  mid-song toggle. The mark is the boundary it replaces from, wherever in the footer
  it sits. Every decorated embed gets a suffix — the environment alone is always worth
  showing — so removing one is `strip_debug_footers`' job, on the debug-off side.
- **The suffix starts a line of its own** whenever the embed already carries a footer,
  through `util.join_footer`, so every place that writes one joins identically. Inline it continues
  that footer, and Discord wraps the run at the card's width — mid-segment, so the two
  read as one paragraph. The break is written only when there is a base to separate
  from, comes off with the suffix when a `--disable` strips it, and survives a
  near-limit footer because the clip falls on the base.
- **The suffix itself is two lines**: where the request ran (environment, elapsed-ms,
  shard, and the sampler's cpu/mem/lag), then what it counted (tasks, pool workers,
  and the trace id). `debug_footer` writes that break for the same reason the one
  above exists — left to Discord the wrap lands mid-segment, and a 32-hex trace id
  makes it certain on any card. Only the first line carries the mark, since
  `_strip_debug_suffix` cuts from there and a second one would strand the counts.
  A line absent leaves no break behind: a card with no snapshot and no span is one
  line, and the dashboards' string form is one line plus its counts.

`RuntimeSampler` feeds the runtime segments on the bot's NP tick cadence
(`sample_interval_secs()`, floored at 1 s and capped at 5 s, re-read each tick, so a
`-settings bot np-refresh` change reaches it within one interval), running only while some
guild is effectively debug-enabled.

### Analytics rendering

`-analytics` is one PNG plus one embed, sent as a single `ctx.send`. Three decisions
carry it, and each was measured rather than assumed.

**The library.** matplotlib (Agg), at 460 ms per render and ~123 MB installed. Pillow
renders the same six panels 24x faster (19.5 ms) but renders *primitives*: that version
has no axis tick labels on four of the six panels, no legend, no colorbar and aliased
lines, so the 19.5 ms is not a like-for-like number. Every one of those is bespoke
layout code whose failure mode is *visual*, i.e. invisible to the test suite. seaborn is
a styling layer over matplotlib that adds pandas and scipy (~90 MB) to restyle six
panels an `rcParams` dict covers; plotly's static export ships a headless Chromium;
Discord does not render SVG attachments inline, which disqualifies pygal outright; and
any external renderer ships guild listening data to a third party, inverting the
consent gate `HISTORY_ARCHIVE_ENABLED` exists to be.

**A process, never a thread**, and the *event loop* is the reason. matplotlib's figure
construction is pure Python holding the GIL and so is discord.py's audio player thread,
so they contend directly:

| Where the render runs | Loop lag p50 / max | Audio-frame lateness max |
|---|---|---|
| on the event loop | 389.55 / 389.55 ms | — |
| in a `ThreadPoolExecutor` | 3.61 / **108.07** ms | 76.88 ms |
| 4 renders / 2 threads | 4.76 / **183.71** ms | 83.91 ms |
| in a worker process | — | **4.23 ms** (idle control: 5.00) |

A thread keeps the loop mostly responsive and still spikes to 108 ms, and to 184 ms
under concurrency — and every guild's command latency and every heartbeat rides that
loop. The audio-frame counts prove less than they look like (`_do_run` uses an absolute
deadline with drift correction, so one ~60 ms stall is counted once per frame while the
loop catches up, and no frames are dropped), which is why the loop measurement carries
the decision on its own.

The pool is `src/chart_pool.py` — a second `YtdlpPool` with `max_workers=1` and its own
`name=`. Reusing the class inherits lazy creation, heal-once, the bounded off-loop join
and worker-log plumbing for a ~15-line diff. Reusing the *instance* would not: those
four workers each hold yt-dlp at 80-120 MB and adding matplotlib's ~173 MB to all four
costs ~700 MB for a command that may never run, while a render would queue behind 1-4 s
extractions and an extraction behind a render, delaying `-play`.

**The worker is warmed at startup, and the venv is bytecode-compiled.** Both exist
because the cold path was 2,976 ms — measured in the runtime image, production-shaped
(`__main__` importing `src.main`, so the forkserver holds the bot graph the way it
really does). Three changes took it to 688 ms:

| | cold first render | warm |
|---|---|---|
| baseline | 2,976 ms | ~770 ms |
| + bytecode-compiled venv | 1,668 ms | ~655 ms |
| + `chart_pool.warm()` at `setup_hook` | **688 ms** | ~650 ms |

The bytecode one is not analytics-specific and is the larger systemic win: Poetry leaves
site-packages as `.py` only and the runtime stage runs as uid 10001 against a root-owned
venv, so the interpreter cannot write `__pycache__` and **re-compiles every module on
every import, in every process, for the life of the container**. `import src.main`
measured 3,747 ms against 1,670 ms compiled, `import matplotlib` 2,485 ms against
1,300 ms (medians of 7, page cache warm). That is paid by bot startup, by the
forkserver, and by every yt-dlp worker the first `-play` spawns.

`warm()` runs only when the archive is enabled — `-analytics` is gated on it, so a
default deployment can never reach the pool and must not pay the ~141 MB Pss a resident
worker costs. It is called AFTER `ytdlp_pool.prewarm()`, which is what brings the
forkserver up and pays the entry-module import in it; warming after costs a ~21 ms fork
rather than repeating that. The parent blocks 6.8 ms; matplotlib's import happens in the
worker while startup continues.

A **forkserver preload** of matplotlib (`set_forkserver_preload`) is rejected, and the
reason is memory — measured head to head in the runtime image, one forkserver and one
worker that renders:

| | forkserver | worker | combined Pss | combined Rss | first render |
|---|---|---|---|---|---|
| lazy import (current) | 11.5 MB | 63.0 MB | **74.5 MB** | **101.8 MB** | 1,718 ms |
| `set_forkserver_preload` | 40.0 MB | 49.9 MB | **89.8 MB** | **147.5 MB** | **463 ms** |

Preload costs **+15 MB Pss and +46 MB Rss** because copy-on-write does not hold: the
forkserver keeps matplotlib for the life of the process, and the worker still
privatizes most of those pages once it renders — its Rss falls by only 4 MB. The
library is paid for roughly twice. Production is worse than the table, because one
forkserver serves both pools, so all four yt-dlp workers would inherit the mapping for
a library they never call — and a matplotlib import failure would then break extraction
rather than one command.

Preload's 3.7x faster cold render buys nothing here, because `warm()` already pays that
cost at startup. The remaining choice was **warm vs lazy**, and warm is **decided**:

- **warm** (chosen): ~139 MB Pss resident for the process's life on any archive-enabled
  deployment, first `-analytics` ~460 ms.
- **lazy**: nothing until the first `-analytics`, then the same ~139 MB, first call
  ~690 ms.

They differ only for a deployment that enables the archive and never runs the command,
which pays 139 MB for nothing. Warming takes that bet deliberately: an operator who
opted into the archive wants its headline feature, and the latency is worth the
residency. Dropping the `warm_chart_pool()` call in `setup_hook` is the one-line lever
if the bet ever stops paying — it is not a defect either way.

#### The charts extra

matplotlib is the only OPTIONAL entry in `[tool.poetry.dependencies]`, exposed as the
`charts` extra. It and its transitive tree (numpy, pillow, fonttools, contourpy,
kiwisolver, cycler, pyparsing) are 133 MB installed — 40% of the venv — and 230 MB of
image once `compileall` emits their bytecode. The archive ships OFF, so the default
deployment can never reach the command that draws with them.

The runtime image is therefore published in two shapes per commit. `CHART_EXTRAS` is a
Dockerfile ARG defaulting to `--extras=charts`, so an unqualified build is the full
image; CI passes it EMPTY for a parallel `-slim` tag family (`sha-<commit>-slim`,
`latest-slim`, `<version>-slim`). Measured: 1.38 GB full, 1.15 GB slim.

The default is the full image on purpose. Slim is opt-in, so an operator already
running `latest` with the archive on cannot be silently downgraded by a tag they did
not change.

What makes the extra cheap is import discipline that already existed for another
reason: `analytics_render`'s module scope is stdlib plus `guild_state`, and matplotlib
is imported inside `build_figure` and the panel helpers, which run only in the worker.
So `musicbot` and `analytics_card` import the module normally in a slim install, and
`chart_pool.chart_available()` — a `find_spec` lookup, never an import — is what
decides. It gates two things: `warm()`, which would otherwise spawn a worker that dies
on the import and stays resident, and `_render_analytics_chart`, which returns `None`
so the card is sent with its numbers and no attachment.

Pairing the slim image with `HISTORY_ARCHIVE_ENABLED=true` is legal and degrades to
exactly that chartless card. `setup_hook` says so once at startup, because the only
other signal is a per-invocation log line and a card missing its chart is
indistinguishable from a render that failed.

`just pins` asserts the extra's NAME across the four files that spell it. A typo is
silent in the worst direction: poetry ignores an unknown extra, so the build succeeds
and ships an image whose charts are simply absent.

#### Known limits of this design

Recorded rather than fixed, because each is a trade rather than a defect.

**A hung worker is not recovered.** `run()` heals a *dead* worker (`BrokenProcessPool`)
once, but a worker that is alive and stuck is invisible to it, and `max_workers=1` means
one such call disables `-analytics` process-wide until restart. Recycling the executor on
a render timeout would fix it and would also defeat the late-render cache write above,
which exists because a slow render is far more likely than a wedged one. Deliberately
not built on a speculative trigger; if it is ever observed, the fix is a `_replace()`
on the timeout path and the cache write has to move behind it.

**matplotlib is a mandatory dependency for an opt-in feature.** The *import* is already
gated and costs nothing: it happens inside `build_figure`, in the worker, and
`grep -c matplotlib /proc/<pid>/maps` is **0** for the bot, the forkserver and every
yt-dlp worker on a running container — only the chart worker maps it. A runtime
`if archive_enabled: import matplotlib` would therefore change nothing.

What is not gated is the **install**. matplotlib and its dependencies are 147 MB of the
venv's 308 MB, so every deployment carries them — including the default
`HISTORY_ARCHIVE_ENABLED=false`, which can never reach `-analytics`. Because they land
in the same layer as `poetry install`, every dependency bump re-pushes all of it.

Gating that needs a **build-time** switch, not a runtime one: an optional `analytics`
extra plus a Dockerfile `ARG`, since `HISTORY_ARCHIVE_ENABLED` is read long after the
image is built. The embed-only path it would land on already exists and is tested
(`chart_available()` → card without a chart), so the change is mostly packaging — and
it would make `chart_available()` load-bearing instead of a check for a configuration
this project declares unsupported. The cost is a second install path (Dockerfile, the
test stage, `just install`, CI) that nothing enforces agreement on, for a saving only
an operator who opts out of the default build ever sees.

**The analytics row dataclasses live in `guild_state.py`.** Unpickling a dataclass
imports its defining module, which rules out `history_archive` (asyncpg) and
`analytics_card` (discord); it does not uniquely select `guild_state`, and a dedicated
stdlib-only module would satisfy the same constraint. `TopListener` and `TopSong` are
`-leaderboard`'s board rows as well. They are the only types there whose wire format
lives elsewhere (`analytics_card._WIRE`, plus `leaderboard.to_cache` for those two), so
that file now hosts two conventions. Two coverage tests are the mitigation: one holds
`_WIRE ∪ _SCALARS` to `AnalyticsMetrics`, the other holds each `_WIRE` tuple to its own
row class, with `TopSong.duration_secs` named as the one field the card deliberately
drops — only a defaulted field may be dropped, since `from_cache` rebuilds a row from
the tuple alone.

**Under multi-process sharding every shard would hold its own chart worker** (~141 MB),
warmed at `setup_hook` whether or not any guild it owns runs the command. The
`release_idle()` sketched above is the same fix.

**Orphaned PNG keys.** The key carries the aggregate digest, and the aggregate is
immutable for its UTC day — but a late drainer insert into a completed day, or a
`db-backfill`, moves it. The superseded key is not deleted and lives out its TTL.

**`jit` is left at the server default.** The analytics plan carries ~20 InitPlans, so a
large guild's 365-day aggregate can cross `jit_above_cost` and pay LLVM compilation on a
query run at most four times per guild per day. Not yet reachable at observed table
sizes; `SET LOCAL jit = off` on the analytics connection is the lever.

The figure uses a **fixed `subplots_adjust`**, not `tight_layout()`, which measured every
drawn string to re-solve a layout that has exactly one answer — 1,263 `get_window_extent`
calls, 266 ms of a 476 ms `build_figure`. It is applied before the panels are drawn,
because `fig.colorbar(ax=…)` steals its space from the parent axes' position at creation
time and an adjustment made afterwards moves the axes out from under the colorbar.

**No idle reaper, and one cannot be built on this class as it stands.** `_close()` sets
`_closed` and nothing clears it, so a reaper calling `aclose()` bricks `-analytics` for
the life of the process — silently, since `run()` heals `BrokenProcessPool` only and
`PoolClosedError` falls through to the embed-only card. The private `_replace()` escape
is worse: it bumps `_generation`, whose contract (read by `-debug`) is "a value above 1
means a worker died abnormally", and calls `shutdown(wait=False)`, the unbounded-exit
shape `aclose`'s own comment measured at 61 s. Reclaiming the RSS needs its own change —
a non-terminal `release_idle()` that leaves `_closed` false — gated on a measurement
that reaping reclaims anything.

**No human-authored string reaches the image.** `python:3.14-slim` ships no fonts at all
and matplotlib's bundled DejaVu Sans covers 5,943 codepoints — no CJK, no Thai, no
emoji, all ordinary in YouTube titles and channel names. In production the failure is
SILENT: warning filters do not cross a process boundary, so the spawned worker starts
with the defaults, emits one unstructured line to raw stderr (bypassing the
`QueueHandler → QueueListener → Loki` plumbing entirely) and ships a PNG full of tofu.
`_ascii_safe()` is therefore the only guard and it *raises* — never an `assert`, which
`python -O` strips. Titles, uploaders and requester names render in the embed, where
Discord's own full-Unicode stack, masked links and live mentions all work.

`query_source` is the one archive-derived string that legitimately reaches the figure,
in the legend. What makes it safe is its character DOMAIN, not membership in a fixed
list: `sources.py` stores a parsed hostname accepted against `[a-z0-9.-]{1,64}`, so it
can never produce tofu. It is not a closed vocabulary, which is why the dimension is
capped at five plus an `"other"` bucket the renderer mints.

**Panel forms.** Two are load-bearing rather than aesthetic. Panel 6 is a **box /
percentile strip** (`Axes.bxp` over server-computed percentiles — `boxplot` would want
every raw wait shipped from Postgres to re-derive them): box p25-p75, median p50,
whiskers p10-p90. Bars per percentile, which it briefly drew, invite reading five
independent quantities where there is one distribution. Because those whiskers are not
`bxp`'s 1.5x IQR default, the panel states its own definition. Panel 2 is a **single-hue
sequential ramp**, blue, stepped 700 -> 100 — magnitude, not identity, so a multi-hue map
(magma, viridis) is exactly what the rule forbids: the reader decodes hue instead of
lightness and its floor is a pure black unrelated to the panel. An hour with no plays is
absence rather than the ramp's floor, so it takes the panel colour and recedes
(`vmin=1` plus `with_extremes(under=…)`, never the pending-deprecated `set_under`).

**Palette.** The dataviz reference palette's dark steps in its validated slot order
(`#3987e5, #d95926, #199e70, #c98500, #d55181`, plus `#9085e9` for `"other"`). Ordering
is the colour-blindness mechanism rather than cosmetics: against the `#2b2d31` surface
the worst *adjacent* pair — which is what a stacked bar and a legend are — is ΔE 8.4
under protanopia and 19.3 with normal vision, both clear of the floors. The figure is
explicitly dark because a PNG cannot follow the viewer's theme the way an embed does.
PNG at dpi 110 / 1100x792: Discord renders an embed image at ~550 px wide on desktop, so
that is exactly 2x for HiDPI, and JPEG measured 65% LARGER for this content (93.3 KiB
against 56.6 KiB) *and* lower quality — flat-colour panels with thin lines and text are
the DCT pathological case.

**The chart is an embed image, and it is already at that box's ceiling.** Discord
renders an embed image inside a **400x300** box; this figure fills 96% of it at
400x285. A bare attachment renders larger (~486x350, about 1.5x the area) and was
tried side by side, but the inline card reads better and the split into two blocks is
not worth 1.5x. Clicking either opens the full 1100x792, which is where six panels are
legible at all.

Two things follow, and they constrain any future attempt at this:

- **A taller figure is worse, not better.** The 300px height cap binds before the
  width cap, so a 1:1 image renders 300x300 — *less* area than today's 400x285.
- **Bigger type does not fix it.** Legible inline labels (~9 CSS px) would need 16pt in
  a 200x95 panel. The only real lever is fewer panels, at the cost of metrics.

The cost of keeping `set_image` is one property nothing can verify from this side:
whether an `attachment://` URL in a **re-sent** embed still resolves after the Now
Playing block's later, file-less edits. Live smoke confirms the initial send renders;
the re-send case is server behaviour with a documented class of v10 breakage behind it.
The testable half is that `handle_message_parameters` writes `payload['attachments']`
only when the argument is not MISSING, so both NP edit sites passing neither
`attachments=` nor `files=` is what preserves the file — pinned by a test. If the
re-send case ever does fail, dropping `set_image` for a bare attachment is the known
fallback and costs only the layout.

**The live-dashboard pattern was considered and declined.** `-ping` and `-debug` send a
skeleton and edit it as probes land; applying that here does not fit, and the reasons
are worth recording so they are not re-derived. The six panels are not six pieces of
work — they are branches of one CTE and regions of one figure, and you cannot repaint
one panel of a PNG, so six progressive updates means six full re-renders and six
re-uploads. `dashboard.safe_edit` takes `embeds` only, and adding a file on edit is
documented v10 breakage. There is no straggler to route around: that driver was built
for "real IO across several services", and this command touches one, with a warm path of
~66 ms of SQL plus ~460 ms of render. And an edit-loop-owned message must bypass
`MusicContext.send`, which would cost the NP block. `background_typing(ctx)` covers the
one real gap — the ~2.0 s first invocation in a process.

### Settings resolution

`-settings` holds values at two scopes: bot-wide knobs, owned by the operator, and
per-server settings. Each scope has one writer.

**Bot settings: override, else environment, else code default.** Each settable knob
(`config.KNOBS`) is one statement in `config.py`:
`ping_tick_secs = _secs("PING_TICK_SECS", 1.0, minimum=…)`. `_secs` and `_count` parse the
variable at import through `_float_env`/`_int_env` and return a `Knob[float]` or
`Knob[int]`: a frozen handle holding the variable's name, its kind and the floor the parse
enforced. Calling the handle (`config.ping_tick_secs()`) returns the knob's **override**,
else its **baseline**, both read at call time. Everything else that names a knob — the
registry's `SettingSpec(knob=…)`, the `-debug` rows, the hash field `Knob.field` — holds
the handle or derives from it, so a new knob is that statement and its `SettingSpec`.

The handle holds no value. Baselines and overrides live in two private maps keyed by
variable, which a handle reads through the module's globals, so a handle built before a
reload of `config` reads what the reload parsed. Production never reloads `config`; the
test suite does, under a registry that holds handles. A handle's identity does not survive
that reload, so nothing keys on the handle itself: `BotSettings` and `knob_spec` key on
`Knob.env`.

- **One writer.** A knob's `set_override` and `clear_override` are called in `src/` only
  by `BotSettings` (`src/settings.py`). `set_override` checks the value's type — a `bool`
  for either kind, a non-int for an int knob, raise `TypeError` — and nothing else:
  bounds belong to the registry, and `BotSettings` checks `in_bounds` before it calls.
  `override()` is a read-only view, open to any module; `baseline` is read only by the
  registry and its cards, which show both values.
- **Consumers call the knob when the value applies**, never its baseline and never
  at import. When that is differs by consumer: a per-tick read (the heartbeat, the
  runtime sampler) lands after the tick in progress, a per-invocation read (`-ping`,
  `-debug`, `-analytics`, each `-play`'s admission and resolve wait, each stream probe) at
  the next one (a playlist card reads its delay, tick and ceiling as it is entered), and a
  value built into a long-lived object at its rebuild — a guild's
  resolve semaphore, once its in-flight requests have all retired.
- **`TestBotKnobsAreReadAtCallTime`** holds that rule over every `src/` module in one AST
  pass, matching identifiers by name, so an aliased import is caught without tracking it.
  **G1**: no read of a knob's baseline (`.baseline`, or `_BASELINES`) outside `config.py`,
  `settings.py` and `settings_card.py`. Importing a handle by name is not one: it reads
  when called. **G2**: no knob called when a module is imported or a
  `def`/`class` statement runs — module and class bodies, decorators and parameter defaults;
  function bodies, lazy annotations and a knob passed uncalled are fine. **G3**:
  `set_override`/`clear_override` called only in `src/settings.py`. **G4**: no knob read in a
  pool worker's entry function or any same-module function it calls by bare name, since a
  worker re-imports modules with environment values only; the test asserts each entry still
  exists. The same walker runs over a synthetic source holding every shape, and must report
  exactly those lines. A knob reached through `config.KNOBS[...]` or a `SettingSpec.knob` is
  invisible to G2 and G4, which match the accessor's name; every such read in `src/` sits
  inside a function body.
- **`-debug` shows what is in force.** The knobs' Config-block rows are derived from the
  registry, in the order `-settings bot` lists them; each holds its handle and carries no
  fallback. `render_config_value` renders it at render time through the
  registry's `format_value`, with the `-settings bot` card's labels: `3s (default)`,
  `3s (env)` (the parsed baseline, not the raw string), `5s (bot owner; env 3s)` or
  `5s (bot owner; default 3s)`. An environment value outside the chat range is honoured
  and renders `0.5s (env, outside chat range)`: a chat write can only move it back inside,
  which is how a single-server install keeps `PLAY_RESOLVE_CONCURRENCY` at the full pool.
  Every other row is env-only and renders its raw string, since its value cannot change
  after import.
- **`-debug`'s "This server" block lists the server settings changed here**, which everyone
  can see, so it names server settings only, by the names the card prints (`card_name`):
  `loudness peak, leave-when-idle 10:00 (2 changed)`, with the card's `not saved`
  and `bot minimum` labels. A setting still following
  the bot is left out. It reads `GuildSettings.peek()`, so the snapshot never waits on Redis,
  and it adds `stored values not read yet` until a read has covered every field: `-debug`
  is how a Redis outage gets diagnosed, and "none changed" would be false during one.
- **Two maps, `Literal` keys.** Each accessor's return type is its map's value type, with
  no `cast`. The keys are `Literal` strings rather than an `Enum` because
  `importlib.reload(config)` would mint new enum classes, and a registry built before
  the reload would hold members that fail `isinstance` against them.
- **Reload.** `importlib.reload(config)` rebinds both maps empty and re-parses every
  baseline, so a reload drops overrides rather than leaving a captured value stale.
  A cog reload does not reload `src.config`, so overrides survive
  `reload_extension("src.musicbot")`.

**Where overrides come from.** `bot:{application_id}:config` (`BotConfigStore`, a mapping
by `Knob.field`): one hash per application, so a dev bot and a prod bot sharing a
Redis cannot retune each other. `setup_hook` builds `MusicBotApp.bot_settings` after the
Redis pool, and after `load_extension` spawns `BotSettings.hydrate_until_read()` without awaiting
it. Until the read lands, every knob runs on its environment value.

- The read runs under `CONFIG_IO_TIMEOUT_SECS` (2s). A failed or timed-out read logs one
  WARNING, leaves `hydrated` False and is retried with the guild retry's backoff (1s to
  60s) until one lands. While `unread`, the
  `-settings bot` card and a bot setting's detail open with a warning, a bot write's reply
  names nothing as the value it replaced, and `-debug`'s `BOT_SETTINGS_OVERRIDES` row
  says the stored values are not read yet, since every knob shows its environment value.
- A stored value outside the registry's current bounds is skipped with a WARNING, never
  applied and never an abort: the key outlives builds, and a build can change bounds.
- One INFO lists every override applied, and each override that shadows a **set**
  environment variable draws a WARNING naming all three ways back: `-settings bot <key>
  reset`, `just bot-settings reset <application_id>` and `BOT_SETTINGS_OVERRIDES=ignore`.
- A knob that `write` or `write_reset` changed while the read was in flight keeps that value,
  and so does a knob whose last write or reset did not reach Redis: a read after a
  failed one would otherwise put the older stored value back.

**Bot writes.** `-settings bot <setting> <value>` and `-settings bot <setting> reset`,
for the operator alone, go through `BotSettings.write`/`write_reset`: one at a time under
its write lock, the store call first, under `CONFIG_IO_TIMEOUT_SECS`, then the override,
so Redis and the process end on the same last write. An unconfirmed store call still
applies, and the card marks the setting `not saved` until a later write lands. While
`BOT_SETTINGS_OVERRIDES=ignore` is set, the command refuses before any store call. A server
write of a key that is also a bot setting (`np-refresh`, `slow-notice`,
`queue-progress-delay`) stays the server's,
and the operator's reply names the bot form.
- Hydration is skipped while `application_id` is None: discord.py sets it in `login()`,
  before `setup_hook`, so only a bot that never logged in (a unit test) lacks one.

**`debug-default` is session-only.** It is the debug mode a server that never chose
follows. `BotSettings.set_debug_default` keeps it in memory and passes it to
`DebugSettings.set_default_override`; `DebugSettings._default` stays the `DEBUG_MODE`
parse, and `default` returns the override when one is set. `cog_load` hands a reloaded
cog's new `DebugSettings` the value `BotSettings` holds, and a restart builds a new
`BotSettings`, which starts from `DEBUG_MODE`. It is never written to the bot hash:
debug mode publishes the whole process's load figures on every embed in every server
that follows the default, and a stored `on` would keep doing so after the variable was
deleted.

**Ways back from a harmful stored override without chat.**

- **`BOT_SETTINGS_OVERRIDES=ignore`.** `setup_hook` reads it immediately after
  `HISTORY_ARCHIVE_ENABLED`, before the Redis pool, so a garbage value refuses startup
  (`apply`, empty or unset apply what is stored). With `ignore`, hydration never reads
  the key and logs one WARNING naming it, and `BotSettings.write` and `write_reset`
  refuse every stored setting; `debug-default` is never stored, so it stays settable. The key is
  left in place: removing the variable and restarting brings its values back.
- **`just bot-settings`** lists every `bot:*:config` hash on the compose Redis, and
  `just bot-settings reset <application_id>` deletes one. The running bot keeps its
  in-memory overrides until it restarts.

**Server settings: stored choice, else registry default.** `guild:{id}:config`
(`GuildConfig`) holds what a server chose; an absent field means "never chose". Every
stored numeric value is inside `CONFIG_DOMAIN`, because `GuildConfig.__post_init__`
reads anything else as unset wherever a `GuildConfig` is built, the legacy `:state`
volume included. `MusicBot.guild_settings` (`GuildSettings`, `src/settings.py`) caches
each guild's config and is the only writer of the key.

- **Hot paths never await it.** They read synchronously (`peek`), because an awaited
  read against a stalled Redis holds for its socket timeout and the pool's retries,
  and would stall the playback loop or a send for all of it. `TestHotPathsNeverAwaitSettings` fails an await on
  `guild_settings` in the hot-path modules, allowing exactly one: restore's SEED write.
- **Three readers fill the cache.** A restoring player seeds it from the snapshot it
  already reads (`seed`); `on_ready` hydrates every guild before recovery
  (`_recover_after_ready` awaits one `hydrate` pass, then spawns the restores, so the
  pass's batches — one pool connection at a time — finish before the per-guild fan-out
  takes every connection the pool has; each batch is merged before the next is read, so no stretch
  between awaits grows with the guild count), with a retry that backs off from 1s to 60s for any guild a
  failed or timed-out batch left out; and `load` reads one guild on demand,
  single-flight, for a command. A read that fails caches nothing: an unread guild
  keeps its current entry and falls back to defaults for what it does not know.
- **A write on an uncached guild creates a partial entry** holding only that field. The
  others read as unset, exactly as before the write, and `is_complete` stays False
  until a read covers every field. Guilds that never chose share one `_EMPTY` entry.
- **One writer, one order.** `write`, `reset` and `forget` take a per-guild lock
  (refcounted, dropped when idle), make one store call under `CONFIG_IO_TIMEOUT_SECS`
  (each field maps to exactly one store method, and a SET passes the bot's
  `application_id` as the `writer_app_id` stamp), then commit synchronously: stamp,
  cache, the unpersisted mark, the `debug_mode` projection into `DebugSettings`, and
  the live player's `volume` or `loudness`. The store call comes before the stamp, so a
  read resolves either before the commit, which overwrites it, or after, when the stamp
  makes it skip the field. The live assignment is in the commit because restore's gate
  reads the stamp. `TestGuildConfigHasOneWriter` fails any other caller of the store's
  config writers. `persisted=False` means *not confirmed*: a pipeline sends before it
  reads, so a timed-out write can still land, and the reply says it applies until the
  bot restarts.
- **The merge rule** (`seed`, `hydrate`, `load`): nothing for a guild forgotten since
  the read began; otherwise every field not stamped since it began and not marked
  unpersisted. An unsaved write keeps its value until a later write reaches Redis,
  which is what its reply promised.
- **Stamp pruning.** Stamps and forget marks are compared only with a `started` value
  from an open `reading()` registration, so each is dropped once it is at or below the
  lowest open one (or the counter, with none open): an absent stamp compares as never
  set, which is already the answer for every such read. With no read in flight both
  maps are empty.
- **Restore ordering.** `_restore_state` first takes the volume and loudness the cache holds,
  so a player built after a write that did not reach Redis plays that write, as does a
  player with no store or no readable snapshot. It then registers immediately before
  its snapshot read and stays registered through the SEED write. `seed`'s accepted set gates the loudness,
  the volume and the legacy migration alike, and the migration re-checks the stamp
  under the guild's lock, because a `volume reset` can commit while it waits.
- **Forget.** `on_guild_remove` calls `forget`: a bounded `clear_config`, then the entry,
  stamps and marks are dropped and the guild is marked forgotten, so a read that began
  earlier merges nothing and a write queued behind it is refused rather than recreating a
  no-TTL key.

**The orphan sweep.** A guild removed while the bot is offline raises no
`on_guild_remove`, and its key has no TTL. Once per process, after the first
`on_ready`'s restores have all returned, `GuildSettings.sweep_orphans` forgets a key
only when both hold:

1. **Its guild is not in `bot.guilds`**, checked when the key is listed and again,
   synchronously, just before its `forget`. At that point the cache is complete:
   discord.py dispatches `on_ready` only after every shard in `shard_ids` received READY,
   READY's guild list (unavailable guilds included, as stubs) is cached synchronously, an
   outage's `GUILD_DELETE` keeps the guild cached, and a reconnect never clears the
   cache — so a later `on_ready` could find no new orphan, and a stale extra guild errs
   toward keeping its key.
2. **Its `writer_app_id` is this application's id.** `guild:{id}:config` carries no
   application id of its own, and a dev bot and a prod bot can share one Redis, so
   membership alone would let a dev bot delete the config of every prod guild it is not
   in. An unstamped key — written by an older build, or by a new build rolled out
   elsewhere first — is never a candidate. The stamp names the last writer, not every
   user: in a guild both applications serve, the key is shared like every other
   `guild:{id}:*` key, so whichever wrote last removes it once it was removed from that
   guild while offline, as `on_guild_remove` does for a removal seen live.

It is skipped in a process given a subset of shards (`shard_ids` set: it sees a subset of
guilds) and while `application_id` is None. The listing is a `SCAN` loop with every call
bounded (a failure deletes nothing and logs one WARNING), the stamps are read in pipelined
batches, and the deletes run one at a time through `forget` — at most 500 per start,
stopping at the first unconfirmed DELETE or when the bot closes — ending in one INFO
counting what was removed, skipped and left. A guild re-added between the re-check and
its DELETE loses the stale config, the same outcome as a removal the bot saw live.

## Design Decisions

### yt-dlp three-phase pipeline

The queue stores lightweight `QueueObject`s rather than fully resolved `YTDL` objects. Full stream extraction is deferred to just before playback so signed YouTube CDN URLs are as fresh as possible when FFmpeg starts. For a link, Phase 1's unified single extraction warms both the `ytdl:source` (24 h) and `ytdl:stream` caches in one yt-dlp call at enqueue time, so Phase 2 is a cache read; for a search it warms only `ytdl:source`, and the Phase 1b prefetch performs the stream extraction — as it already does for the entries that skip the unified path (playlist items, requeues). A cold search therefore costs **four** HTTP requests (the search POST; then the watch page, player API and manifest at prefetch) against the unified path's five, since `youtubetab:skip=webpage` removed the homepage fetch both paths used to open with. What doubles is the number of yt-dlp *calls*, not the traffic; time-to-audio on an empty queue is unchanged (0.65 s + 1.86 s against 2.46 s).

### Keeping `_prefetch_next_song`

Even with enqueue-time prefetch warming the cache, `_prefetch_next_song` still constructs the `YTDL` object (starting the FFmpeg process) while the current song plays — the next song's FFmpeg process has already buffered data when `play_next` fires, achieving zero inter-song gap.

### `GuildQueue` owns the structure

Earlier revisions kept parallel queue collections on `MusicPlayer`, synced by call-site discipline; they became two private legs, and are now one deque plus a cursor. Nothing outside `GuildQueue` can move either, every Redis-touching mutation runs under the class's one mutex, and the claimed prefix survives a bulk mutation because nothing before the cursor moves. The one accepted residual race (commit → LPOP handoff) is documented in the module docstring rather than papered over.

### Schema module with golden fixtures

Every persisted byte is defined in `guild_state.py` as frozen value objects with explicit converters, and the wire formats are pinned by golden-fixture tests. Rolling restarts mix old and new writers, so serializer changes must keep old entries readable. The `"qobj"` discriminator string is kept verbatim from the original serializer for exactly this reason.

### At-most-once delivery for crash recovery

`current_song` is written when a song begins and deleted when it stops ([The parked song](#the-parked-song)); one present at startup means a mid-song crash. Recovery re-enqueues the song in-memory only (`persisted=False` — it never touches the Redis list, and `finish_failed_dequeue()` skips its LPOP) and clears the field immediately, so repeated crash-restart cycles cannot accumulate duplicates. The start transaction (`pop_queue_and_start_song`) makes the LPOP and the state write atomic, closing the historical at-most-once window for normal dequeues too.

### `-play --now` interjection via front-inserted resume entries

`-play --now` interrupts the current song and hands it back afterward without any new task, timer, or side channel: the parked song becomes an ordinary `is_resume` `SongQueueEntry` LPUSHed to the front of the queue (`put_front`), carrying its `position_secs` as `ts` and its paused state as `start_paused`. The loop replays it through the same `-ss`/seek path any `?t=` song uses, so resume fidelity and crash recovery come for free. The only extra state is `_skip_history_for` (so a parked song is logged to history once, at its resume tail, not twice). Interjections **stack**: an interjection on top of an interjection parks that song too, and the queue unwinds LIFO. One `_skip_history_for` slot is still enough at any depth — each interjection stops exactly one song, and that song's loop iteration consumes the marker before the next can finish resolving.

### Persisted unresolved entries

Spotify playlist tracks are enqueued as unresolved `QueueObject`s carrying their `ytsearch:` term, to keep `-play` fast for large playlists (metadata comes from Spotify's cached API, not N yt-dlp calls). They are **not** prefetched at enqueue time (no YouTube URL yet; N searches would saturate the extraction pool), but they **are** persisted to the Redis queue as ordinary `"qobj"` wire entries carrying their `ytsearch` term, and survive restarts.

### Now Playing block attached at send time

The NP block is prepended to every outgoing message in the player's channel (via `MusicContext.send`) rather than re-sent or edited-in afterwards: response + block form one atomic message, so the live bar is never buried and never flickers. Host adoption is pointer-first and gated on the song still being current, because a send's `await` can cross a song boundary.

### Frame-counted playback position

Position is derived from `YTDL.read()` call counts rather than wall-clock timestamps. discord.py's `AudioPlayer` skips `read()` entirely while paused, so the counter freezes for explicit pauses *and* involuntary stalls (voice-gateway reconnects) with zero manual bookkeeping — an accumulator approach would only see explicit pauses.

### Errors degrade persistence, never playback

Every `GuildRedisStore` method catches and logs Redis exceptions internally. Redis being down means no crash recovery and cold caches — playback, queueing, and embeds keep working from in-memory state.

### Per-guild isolation

`MusicBot.mps: dict[guild_id → MusicPlayer]` gives each guild an independent player. `cleanup()` pops the entry atomically (first caller wins — a concurrent voice-state event can't double-clean), cancels all five per-guild tasks, retires the NP host, disconnects, and clears the connection info.

### Distributed recovery lock

`lock:guild:{id}:recovery` (`SET NX EX 60`) admits one restore per guild at a time. Its contention is mostly *not* cross-instance — `AutoShardedBot` puts every shard in one process, and Discord routes a guild to exactly one shard, so even multi-process sharding gives a guild exactly one restorer. What it does contend with is repetition inside one process: `on_ready` re-dispatches on any reconnect that fails to RESUME, and `restore_guild`'s `guild.id in cog.mps` early-out does not cover the window, because `mps[guild.id]` is assigned only *after* the voice connect. Two processes overlap only when their shard assignments do — a surge-style rolling deploy, or a second bot started by hand against the same Redis.

The lock is not the last line of defence there. `abc.Connectable.connect` registers the voice client via `state._add_voice_client(...)` **before** its first await, so a second concurrent `restore_guild` in the same process raises `ClientException` and never reaches `MusicPlayer(...)`. The lock's job is to stop the duplicated work and the duplicated user-facing notice ahead of that.

`acquire_recovery_lock` answers True (this restore holds it), False (another does) or None (Redis failed). `restore_guild` skips the guild on either refusal, logging a failure as a WARNING that names the lock and a held lock as a restore already in progress; a skipped guild is retried by the next `on_ready`. A failed `SET` that landed leaves the lock to its TTL.

The 60 s TTL auto-expires if the holder crashes before releasing. The value is a per-acquisition random token so release can compare-and-delete under WATCH/MULTI: a holder whose lock expired mid-recovery must not delete the lock its successor now owns, which would admit a third restore and produce exactly the double-restore the lock prevents.

### `AutoShardedBot`

Discord requires sharding at 2500+ guilds. `AutoShardedBot` negotiates shards automatically within the single process; migration to multi-process sharding (with Redis Streams for cross-process queues) is planned at far larger scale.

### `volatile-lru` eviction policy

With 256 MB `maxmemory` and `volatile-lru`, only TTL-carrying keys are eviction candidates — all caches and all `guild:*` runtime keys, every one reconstructible (caches) or re-creatable (runtime state). Four kinds of key are deliberately TTL-less and must never be evicted: `history:outbox`, which holds played-song entries not yet drained to Postgres; `guild:{id}:history`, the capped window `-history` reads and the only source it has; `guild:{id}:config`, which holds each guild's durable choices, where an eviction is a setting silently reverting with no log line; and `bot:{application_id}:config`, the operator's bot-wide overrides, where an eviction returns every overridden knob to its environment value at the next start. An `allkeys-*` policy would let memory pressure destroy not-yet-durable history or a guild's settings, which is why the compose file pins the policy with a do-not-change comment.

### Two-tier data architecture (Redis + Postgres)

The durable/runtime boundary is drawn once: data a user would miss a week later lives in Postgres (`play_history`), except preferences, which live in the Redis config hashes (`guild:{id}:config`), non-evictable and written only by explicit commands; data that only matters to the running player stays in Redis, permanently — the runtime tier is *correctly placed*, not "not yet migrated". Writes cross the boundary through the `history:outbox` Redis **stream**, drained by one background task (replay pending → read new → `INSERT … ON CONFLICT DO NOTHING` → `XACK`+`XDEL`), so the playback loop keeps Redis-only latency, Postgres downtime buffers instead of losing entries, and the dedup unique index makes at-least-once delivery and backfill idempotent by the same mechanism. **Reads follow the same rule**: `-history` shows the recent window and is served from the capped Redis list alone — see [History read path](#history-read-path) — while `-leaderboard` needs the permanent record and is the archive's one reader. The archive is opt-in and a default deployment collects nothing long-term.

### The mock spec cache

`tests/mock_spec_cache.py` memoizes `unittest.mock`'s spec introspection for the whole suite. A spec'd mock spends nearly all its time in `NonCallableMock._mock_add_spec`, which walks `dir(spec)` calling `inspect.getattr_static`, `inspect.unwrap` and `iscoroutinefunction` per attribute; the result depends only on `(spec, _spec_as_instance, _eat_self)`, so it is computed once per class and replayed. `MagicMixin.__init__` is patched alongside it to seed `_mock_methods` before the first `_mock_set_magics()`, so the magic methods a spec forbids are never installed and then deleted. `tests/conftest.py` installs both at import, before collection, so module-level mocks are covered too. Measured on the full suite, it saves about a sixth of the CPU time; that is the wall-clock saving of a serial run (`just test tests/`), while the gate's `-n auto` run saves only a few percent. A spec'd mock costs roughly an order of magnitude less than an unpatched one.

**The operating rule is that a spec class must not be mutated once it has been used as a spec.** The cache answers from the snapshot it took the first time it saw the class, so a `patch.object` or `monkeypatch.setattr` on a spec class makes every later mock of it silently wrong — a child that comes back `AsyncMock` instead of `MagicMock`, or an attribute that raises where the real class allows it. Two mechanisms bound that. `check_for_drift()`, called by a session fixture, compares every entry against its class at the end of the run; it therefore catches a mutation still standing then and **not** one already reverted, which is a real limit and is asserted as one. `MOCK_SPEC_CACHE_STRICT=1` covers the reverted case by re-checking each entry where it is served, raising at that mock and naming the test holding the patch — the cost is the speedup, so it is a debugging mode. A drift line carries the class in the MRO that supplies the attribute and the test that filled the entry, because the session fixture raises during teardown of whichever test happened to run last.

The container tier runs the suite with the cache **off** — `MOCK_SPEC_CACHE_DISABLE=1`, set in the Dockerfile's test stage so the justfile and `ci.yml`, which issue their own `docker run`, cannot drift apart on it. That makes `container-test` a reference run against stock `unittest.mock`: a divergence the guards above do not anticipate surfaces as two jobs disagreeing over the same tests. The cache's own tests skip themselves when it is off and so run in the venv tier alone, which is what keeps both the patched and the unpatched path covered on every push.

A test that must replace an attribute on a spec class can stay payload-neutral by decorating the replacement with `functools.wraps(original)`: `_spec_asyncs` is derived after `inspect.unwrap`, so a wrapped stand-in leaves the entry true. `tests/conftest.py`'s `Spotify` session tracker and `tests/test_musicplayer.py`'s `MusicPlayer.loop` stub both rely on this.

The module patches private CPython internals, so it guards the shapes it reads — both signatures, the exact set of `__dict__` keys `_mock_add_spec` writes, the defaults `mock_add_spec()` relies on, and that the payload is independent of `spec_set` — and declines to install rather than failing the suite when a guard trips or the interpreter is newer than `_VERIFIED_BELOW`. An unpatched run is slower and still correct. `MOCK_SPEC_CACHE_DISABLE=1` switches it off the same way. Because its blast radius is the whole suite, it is the one file outside `src/` that the coverage gate measures.
