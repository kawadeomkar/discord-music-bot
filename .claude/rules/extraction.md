---
paths:
  - "src/youtube.py"
  - "src/ytdlp_pool.py"
  - "src/sources.py"
  - "src/spotify.py"
  - "src/short_links.py"
  - "tests/test_{youtube,ytdlp_pool,sources,spotify,short_links}.py"
---

# Extraction: the yt-dlp pool, client strategy, stream healing and Spotify

The path-scoped half of CLAUDE.md: its golden rules apply here, and cite by number.

## Architecture

### yt-dlp: process pool, client strategy, caching, healing

**Process pool** (`ytdlp_pool.py`): extraction is half GIL-bound (JSON, signature
decryption, format selection), so it runs on a `ProcessPoolExecutor`
(`YTDLP_POOL_WORKERS`, default 4; ~80–120 MB RSS each). Lifecycle only — the callable is
supplied per call, which is the seam tests use. Lazy creation (workers re-import parent
modules under spawn); `prewarm()` from setup_hook; a `BrokenProcessPool` (e.g. OOM-killed
worker) is healed by rebuild-and-retry ONCE, and `max_tasks_per_child=16`
(`_MAX_TASKS_PER_CHILD`) replaces a worker before it grows enough to get there — RSS
climbs ~5 MB per extraction and never flattens, so 16 caps a worker near 300 MB. The
start method is passed EXPLICITLY (`_pool_context`): a task budget with no `mp_context`
makes CPython force `spawn`, which on Linux replaces 3.14's forkserver default and
measured 23–30× slower worker startup. The chart pool opts out
(`recycle_workers=False`): its one worker would re-import matplotlib on every
replacement. Worker logs travel a
multiprocessing Queue → parent `QueueListener` → the parent's handlers (so yt-dlp's
SABR/PO-token/signature warnings — the early-warning system for YouTube rule changes —
reach Loki structured, with `worker_id` and propagated `trace_id`). A second, OPT-IN queue
(`progress_sink=`) carries a playlist resolve's per-entry progress out to the
queue-progress card: bounded, drained on a THREAD, and **rebuilt on a break-heal**, unlike
the log queue beside it — a worker SIGKILLed mid-write holds the queue's `_wlock` forever,
so reusing it across a heal is exactly the case where every later `put_nowait` raises
`Full`, silently and for the life of the process. Two separate rules govern its shutdown:
`cancel_join_thread()` in the worker, without which every restart during a playlist
resolve costs the full 10s shutdown timeout; and stopping by a FLAG after the join rather
than a sentinel, which makes the workers' state irrelevant — after `terminate_workers()`
that `_wlock` is a POSIX semaphore nothing will release, so a parent write could block
forever. See docs/ARCHITECTURE.md#progress-out-of-a-yt-dlp-worker. Results are made
picklable and small in the worker: exceptions flattened to `ExtractionError` (yt-dlp's
own exceptions carry live tracebacks and can't cross), successes `_slim_info`'d
(sanitize + drop `formats`/`thumbnails`/etc., commonly 100 KB–1 MB nobody reads). The
one thing kept out of `formats` is the **fallback audio ladder**: `_slim_info` mines
the top `_STREAM_CANDIDATES` (3) audio-only formats into `audio_candidates` first,
because after the drop those URLs exist nowhere in the process.

**Host guard** (`src/hostguard.py`): the extraction pool is built with `guard_hosts=True`,
so each worker wraps `socket.getaddrinfo` and refuses any address off the public internet,
for the pasted link and every redirect hop alike; the probe session's `GuardedConnector`
does the same for the media URL, where a refusal is DEAD. The PO-token sidecar is exempt
in the workers only. See `docs/ARCHITECTURE.md#fetch-host-policy`.

**Client strategy** (comment block above `_EXTRACTOR_ARGS` in youtube.py):
the config names **no client of its own** — it passes `default`, yt-dlp's own list
(`tv_samsung,visionos` at 2026.11.23), and subtracts `tv_samsung`: its URLs 403 until
the info-dict's `available_at` (a pre-roll ad window, ~4–5 s), and the probe and ffmpeg
fetch at once. Tracking upstream's default IS the strategy: yt-dlp moves it when YouTube
breaks a client. Any client name in these docs is a record of what `default` resolved to
at the time — **re-verify on every yt-dlp bump**. `visionos` carries playback (no PO
token, no JS player, audio-only 251/opus over https). The fallbacks are yt-dlp's own,
per video: for a made-for-kids video `visionos` refuses, it appends `web_embedded` (only
with a JS runtime) and `ios_producer`; for an age-gated one, `web_embedded`, whose
muxed itag 18 waits out the same kind of ad window and so probes DEAD. Both extras
exist for `web_embedded` — Deno (`deno` extra) + yt-dlp-ejs (`default` extra) solve its
JS challenges, and the **bgutil PO-token sidecar** (compose service on :4416, plugin pin
asserted by `just pins`) mints the GVS token its https formats need. A failed solve is
silent until a video needs the fallback, and yt-dlp then reports `visionos`'s reason
("This video is not available"): a `[jsc] Error solving` warning ahead of the `ERROR`
means the solver, not the video. Format ladder
`bestaudio/best[height<=360]/best` — the 360p cap matters: on the muxed fallback rung,
plain `best` would stream ~120 MB of 1080p video per song just for ffmpeg's `-vn` to
discard. `_record_serving_format` warns once per format_id when serves degrade to
muxed/HLS (the observable symptom of the primary path being down). `youtubetab:skip=
webpage` drops the 878 KB homepage every search and playlist extraction used to open
with — read by youtube:search and youtube:tab alike, and inert without cookies. Degradation ladder is
designed so every rung lands on a previously-working configuration.

**Revoked-URL healing** (`_resolve_playable_stream`): a revoked URL fails in the worst
way — ffmpeg 403s and exits, discord.py reports "song finished", silence. So every URL
is probed pre-play, and the probe walks the mined ladder: **sideways before in place.**
The next format is a ~100 ms probe against a 3–5 s re-extraction that would re-select
the *same* format — curing a stale URL but not a format YouTube has stopped serving. A
winning fallback is promoted onto the info-dict wholesale (URL plus format shape, so
`_record_serving_format` and the source's abr/asr/acodec describe what is really
playing) and the entry is **rewritten**, or a cached ladder re-probes its own dead head
every play until the TTL lapses. A freshly extracted dict is copied before the walk,
since `_extract_once` shares it with every joiner. Only when every rung is dead is the
song re-extracted, up to `_MAX_STREAM_EXTRACTIONS` (**3**) fresh extractions: YouTube
refuses about one lookup in four by its visitor id, and each extraction draws a new id.
The background prefetch spends one. Prefetch and the stream warm probe only the head.
A URL revoked in the seconds between probe and first read is caught post-hoc by
`produced_audio`, and the loop then retries the song (see playback.md). The probe is **tri-state** (`StreamProbe`), and the third
value is load-bearing: a probe that never completed is `UNCONFIRMED`, not `DEAD` and not
`PLAYABLE`. Read as `DEAD` it would fail songs over a blocked probe; read as `PLAYABLE`
the URL gets **cached**, which is how one unreachable CDN edge made a single song
unplayable for a full 30-minute TTL. So an unconfirmed URL still plays (ffmpeg judges
it) and is cached for `_UNCONFIRMED_STREAM_TTL` (120s) — probe failures are
process-wide, so declining the write would stop anything repopulating the cache.
**UNCONFIRMED also ends the ladder walk** where it stands and promotes that rung: every
candidate shares one host and one `expire`, so a probe that could not complete for one
rung will not complete for the next. An
unconfirmed **cached** URL is dropped and re-extracted for a freshly signed one, which
lands on the same edge and format and so cures an early revocation; that drop is FREE
(never charged against `_MAX_STREAM_EXTRACTIONS`), is suppressed once
`probe_path_looks_broken()` says the probe rather than the URL is at fault, and is
declined by the background prefetch (`allow_reextract=False`), whose cancellation every
bulk mutation waits on. HTTP 429/5xx are UNCONFIRMED, not DEAD.
See `docs/ARCHITECTURE.md#yt-dlp-client-strategy` for the measurements behind both.
`_stream_url_ttl` reads `expire` from both query-string
(https formats) and path-segment (`/expire/<epoch>/`, HLS) forms, then caps at 30min.

**FFmpeg**: `YTDL(discord.FFmpegOpusAudio)` with
`-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5` and `-vn`; `?t=`/interject
seeks are a **two-pass `-ss`** — `-ss N` before `-i` for the HTTP range request, `-ss 0`
after it to drop the pre-roll that lands in. Output-side alone downloads and decodes
from 0:00, which YouTube throttles to a stall on a deep offset; input-side alone lands
on the nearest webm cluster, measured **5–10s early**, which `position_secs` would then
overstate everywhere. Volume via `-filter:a volume=` (which is why `-volume` applies from the
song after next — the prefetch has already built the next one at the old level, and
rebuilding it would re-request a signed URL that may since have been revoked).
**Encode bitrate**: `_encode_bitrate_kbps` raises the encoder's 128k target to the voice
channel's own ceiling (capped at 384k) for a LOSSLESS source only — read from `acodec` and
`ext`, since a direct WAV arrives with no acodec. An Opus serve saturates, so raising its
target buys 0.0–0.3 dB; an AAC one 0.6–2.0 dB, not worth doubling its traffic; a lossless
one gains 2 dB at 256k. `ext` is a cached field for the
same reason `audio_channels` is.
**Opus passthrough**: `codec="copy"` remuxes instead of re-encoding. `_passthrough_codec`
is the gate and all four clauses are required, because `-c:a copy` also discards the
`-ac 2 -ar 48000 -b:a 128k -fec -packet_loss` discord.py always emits (the last two are
overridden on the encode path — docs/ARCHITECTURE.md#encoder-mode): `acodec` opus; no filter (ffmpeg
refuses copy alongside a filtergraph — exit 234, zero bytes — so `yt_stream` asks
`_audio_filters` what it produced rather than re-testing volume); `audio_channels` in
(1, 2) (a 5.1 serve reaches Discord as multistream and clients decode only the front
pair); and a `format_id` that is itag 249, 250 or 251 — bare, or with the `-N` track
number a multi-audio-track video carries (`251-23`) — which stands in for the 20 ms frame
duration the info-dict does not report. Any other suffix (`251-drc`) and absent fields
mean re-encode.
`read()` counts AUDIO frames (the first two packets are OpusHead and OpusTags, which
discord.py yields like any other) → `elapsed_secs`/`position_secs` is the single source
of truth for every position surface (bar, presence, paused card, history,
interject resume point) and freezes during any pause automatically.

### Spotify

Optional feature: both `SPOTIFY_CLIENT_ID`/`SPOTIFY_CLIENT_SECRET` present →
`spotify_enabled()`. Status is a three-state `SpotifyStatus` (DISABLED / ENABLED /
INVALID): `cog_load` fire-and-forgets a startup probe (`validate()` — fresh
cache-bypassing token grant + fetch of a known track, 10s cap) and only a genuine
`SpotifyAuthError` (non-2xx grant, or 401/403 on a call) downgrades to INVALID; network
failures are inconclusive and leave it ENABLED. `_require_spotify()` at every dispatch
raises `SpotifyDisabledError` with a status-specific user-facing message. Client caches
the bearer token in Redis (TTL = expires_in − 30s, skipped if that margin would exceed
the token's life) and track/album/playlist lookups. Spotify content resolves to **YouTube
searches** (`"<name> <artist1> <artist2>"`); album and playlist tracks enqueue as
unresolved `QueueObject`s resolved per-song at dequeue, each carrying the requester
itself (`play_pipeline._searches_for` puts it there): the resolve runs long after the
command, when the player's last author is whoever typed most recently. Both walks keep a
`SpotifyTrack` beside every title (name, artists, Spotify's length, the track's page,
its ISRC), index for index, and `_searches_for` sets them as the item's display fields:
that is what `-queue` and the queued card list until the track resolves
(`src/queue_rows.py`).
The **ISRC leads the resolve**: `yt_source` searches `ytsearch:"<isrc>"` before the title,
because the title of a well-known song finds the music video and the ISRC finds the
label's art track (263 s against 234 s for "Shape of You"). A playlist asks for it in its
`fields` mask; an album's simplified tracks carry none, so `_page_isrcs` batches one
`/v1/tracks?ids=` per page, best-effort. Spotify's length then picks between the results
of a FLAT search, which costs the same for five as for one, and an ISRC answer more
than 10 s from it is declined as mis-tagged (`ytdl.isrc_length_mismatch`). Full rule and numbers:
docs/ARCHITECTURE.md#which-recording-a-spotify-track-resolves-to.
An album (`Spotify.album`) returns
the playlist's `SpotifyPlaylist` shape plus its artists and cover, and from there takes
the playlist's path through `queue_source`, the card and every placement; page 1 rides
`GET /v1/albums/{id}` unslotted, pages 2+ take a walk slot (below), a 403 maps to
`SpotifyPlaylistForbiddenError` as the playlist's does, and it is cached only when the
walk counted exactly the album's `total` and kept a title.
Either walk that ends before Spotify's own count sets `SpotifyPlaylist.short`, which the
queued card and the `--now` path turn into a notice. `parse_url` drops a share link's
`/intl-xx/` segment, and a Spotify link of a type the bot does not queue, with no id, or
with an id that is not base62, raises `UnsupportedSpotifyLinkError` — not a
`ValueError`, which `parse_input` would turn into a YouTube search for the link.

**Music search answers a search every term missed.** It is not a rung of
`_search_terms`: once the ladder is exhausted, `yt_source` asks it once, for a search
only, because a signed-out `ytsearch` whose top results hold age-restricted content
comes back EMPTY with nothing in what yt-dlp returns to say so — or answers with an
age-restricted top hit that fails the processed search, which the worker classifies
(`ExtractionError.age_restricted`) and the ladder counts as that term's miss, the
restricted id excluded from the music pick. The flat path cannot see the gate, so
`rescue_age_restricted` re-answers a typed search where its stream fails. `_ytmusic_candidate_url`
sends one music search POST through `ExtractRequest(music_search=True)`: the worker issues
yt-dlp's own request (`_music_search`, two private yt-dlp methods) and parses the answer
itself (`_music_search_entries`), because yt-dlp's parser keeps only a row's title and
drops the top-result card. `_music_pick` takes the card first, then the rows, and
`_music_candidate_matches` gates each on the ask's artist words (the whole name of an
act the answer credits; the candidate must be credited to it, not merely name it in its
title), its song words (tokenized script-aware: NFKC, case-folded, CJK/Thai as character
pairs) and, for a Spotify ask, its length. An ask naming no artist needs the pick backed
by music search itself (the top card, the card's artist, or a matching length). The winner's watch URL resolves
processed. The parser is pinned by recorded responses in `tests/data/ytmusic_search.json`
— re-record them (and re-read `_music_search_entries`) when a yt-dlp bump or a YouTube
change moves the renderer shapes. Why each of those, and what it costs:
ARCHITECTURE.md#the-music-search-fallback, #an-age-restricted-top-hit,
#reading-music-search, #the-relevance-gate.

## Concurrency primitives

| Primitive | Protects |
|---|---|
| `youtube._scan_slot()` (semaphore, process-wide) + `_INFLIGHT_SCANS` | how many loudness scans run at once (`_SCAN_CONCURRENCY`, 2 — one CPU-bound scan keeps about two cores busy), and that a song has one scan however many callers want it: every caller joins through a shield, so a cancelled one never stops it. The scan's deadline starts once it holds a slot; a play's WAIT is bounded separately by `LOUDNESS_SCAN_TIMEOUT_SECS`. `docs/ARCHITECTURE.md#when-a-song-is-measured` |
| `youtube.prefetch_warm_slot()` (semaphore, process-wide) | how many enqueue-time stream warms may hold a worker. A search resolves flat and leaves the stream to `prefetch_stream`, which `queue_put` spawns per song and nobody awaits — so those never pass through `resolves` and would otherwise be bounded only by `PLAY_INFLIGHT_MAX`. Half the pool, and NOT per guild: the harm is a warm queued ahead of another guild's in-band resolve. The loop's own one-ahead prefetch takes `_stream_source` instead and never waits here |
| `_playlist_slot()` (semaphore, src/spotify.py, process-wide) | how many Spotify playlist walks, and album walks past their first page, run at once (2) — Spotify's rate limiter is per application, and a walk is up to 100 requests. An album re-reads its cache once it holds the slot, which is its single flight. The wait is bounded by `PLAY_RESOLVE_WAIT_SECS` (`SpotifyBusyError`), and the semaphore is rebuilt when the running loop changes |
| `_INFLIGHT_PLAYLISTS` / `_PLAYLIST_SUBSCRIBERS` (src/spotify.py, process-wide) | one walk per playlist, awaited through `asyncio.shield` by every caller, each of whose cards receives the walk's page reports; the job writes the cache itself, so a cancelled caller costs nothing |
| `_PROGRESS_SUBSCRIBERS` (src/youtube.py, process-wide) | the cards watching a YouTube playlist extraction. Mutated on the event loop, READ on the yt-dlp pool's progress drain thread (`_publish_progress` copies the list before iterating), so a report can never touch the loop |
| `Spotify._auth_lock` | token refresh double-fire |

## Recipes

**Bump yt-dlp**: it is exact-pinned to a stable release; if `bgutil-ytdlp-pot-provider`
moves too, bump the compose image tag in the same commit. A nightly (`.dev0`) needs
`allow-prereleases = true` on the pin, and `security.yml`'s weekly `ytdlp-stable-watch`
job warns once PyPI has a stable newer than a pinned nightly, since nothing else notices
a nightly quietly becoming permanent. **Test the media fetch, not only the extraction**:
a build whose URLs 403 extracts fine, so the client ladder never degrades and the song
dies at the probe or at ffmpeg. GET the selected URL the moment extraction returns, as
the bot does, and read the info-dict's `available_at` — a lead client whose URLs wait out
an ad window fails every song (why `-tv_samsung` is subtracted). **A pin that falls
behind YouTube's player fails soft**: the JS challenge solver breaks on a new player
version, every extraction logs `[jsc] Error solving`, and only the videos `visionos`
refuses stop playing — treat that warning as a reason to bump. After any dependency
change, `just test-image-rebuild` before `DOCKER=1` recipes. Then run **`just ytdl-formats <url>`**
against a real video and reconcile what it prints with the format claims in
`src/youtube.py` (the client ladder, `_STREAM_CANDIDATES`, the passthrough itag
allowlist) — those claims are empirical and both YouTube and yt-dlp move under them.
Read its `LOUDNESS` line too: `normalize` takes YouTube's own figure from a PRIVATE
yt-dlp method (`YoutubeIE._extract_player_responses`, wrapped by
`capture_player_loudness`), and a bump that moves it fails soft — every song is scanned
again and nothing errors. The line says "seam missing" when that has happened, and
`TestCapturePlayerLoudness` fails in the suite.
Watch `_record_serving_format` warnings
and the `_YtdlpLogger` warnings after deploy — they are the early-warning system for
YouTube-side changes.
