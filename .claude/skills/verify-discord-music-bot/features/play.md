# Play a song

`-play` takes a search phrase or a link (YouTube, Spotify, SoundCloud, or another site
yt-dlp reads), joins the user's voice channel if the bot is not connected, starts the song,
and pins a Now Playing card in the channel. A song sent while another plays is queued
behind it with its position and an estimated start time, shown in each reader's own time
zone. `--next` takes the front of the queue, `--now` interrupts and later resumes the
interrupted song, and `--timestamp` starts a song partway in. A link into the bot's own
network (loopback or a private address, with or without a port) is refused.

## Sub-features

- `play-search` resolves plain words to a YouTube result and starts it.
- `play-link` starts a direct YouTube link, honoring `?t=` as the start offset.
- `play-join` connects to the author's voice channel on a cold start.
- `play-queue-behind` queues a second song: next in line, it becomes the Now Playing card's
  "Up next" block; further back, it gets its own "Queued song — #N" card.
- `play-next` (`-p --next`, `-pnx`) queues at the front without interrupting, with its
  start time.
- `play-now` (`-p --now`, `-pn`) interrupts and later resumes the interrupted song.
- `play-paused`: plain `-play` over a paused song interrupts it; the paused song returns
  playing.
- `play-timestamp` (`--timestamp`, `--ts`, `-ts`) starts one song partway in; past its end,
  nothing is queued.
- `play-refuse-private` refuses a link to a loopback or private address.
- `play-port-link` reads a link that names a port (`host:8080/…`) as a link, not a search.
- `play-refuse-options` refuses a one-dash option, an unreadable time, and two placements.
- `play-refuse-no-voice` refuses with a red embed when the author is not in voice.

## How to get to it (user POV)

- Type `-play <words or link>` (aliases `-p`, `-sing`).
- Type `-p --now <…>` or `-playnow <…>` (`-pn`), and `-p --next <…>` or `-playnext <…>`
  (`-pnx`).
- Put `--timestamp 1:32` (or `-ts 1:32`) before the song, alone or beside a placement flag.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- `$V snap play-before` shows no `now_playing` hash for the guild.
- `.env` sets no `HOSTGUARD_ALLOW_HOSTS`. An entry for `127.0.0.1` would let the
  private-link steps through.

- **Cold start by search.** Type `-play never gonna give you up`. Within ~20s (the first
  play after launch warms the yt-dlp pool) the bot appears under the voice channel row,
  marked Deafened. The command gets `👋` and `👍`, the bot first posts "Ping - latency in
  ms" (the `-join` it ran), then the "Now playing: <title>" card with a progress bar.
- **Playback is real.** Run `$V snap play-started`. The guild's `now_playing` hash names
  the same title, and the snap reads `## ffmpeg children: 1`. Both are required.
- **Queue behind.** Type `-p https://youtu.be/dQw4w9WgXcQ?t=43`. The command gets `👍` and
  no card of its own: the song is next in line, so the bot re-posts the Now Playing card
  with an "Up next" block that names it, with "Starts at 0:43" and "Est. playing at <clock
  time>". `$V state <guild>` shows one entry in the `queue` list, with `"ts":43`.
- **Front insert.** Type `-p --next never gonna give you up`. The command gets `👍` and the
  reply reads "Playing next: <title>", "Plays after <live song>." and "Est. playing at
  <clock time>", under an "Up next" block that now names it. The queue list has two
  entries, with this one first.
- **Interrupt.** Type `-p --now https://youtu.be/dQw4w9WgXcQ`. The command gets `⏯️`, a
  card reads "Playing now: <title>" and "<interrupted song> will resume at `<pos>`.", and
  the Now Playing block switches to it with "⏮ Resumes at <pos>" under Up next. The queue's
  first entry is the interrupted song with `"is_resume":true` and `"ts"` at `<pos>`.
- **Start offset.** Type `-p --timestamp 1:00 https://youtu.be/dQw4w9WgXcQ`. The command
  gets `👍` and a "Queued song — #N" card with "Starts at 1:00" and "Est. playing at <clock
  time>". The queue's last entry has `"ts":60`.
- **Past the end.** Type `-p --timestamp 10:00 https://youtu.be/dQw4w9WgXcQ`. A red embed
  reads "`10:00` is past the end of <title> (`3:33`) — nothing was queued." No reaction,
  and the queue length is unchanged.
- **Option refusals.** Type `-p -now test`: orange "Did you mean `--now`? Options take two
  dashes." Type `-p --now --next test`: red "Only one of `--now` or `--next` at a time."
  Type `-p --timestamp soon test`: red "Couldn't read the timestamp `soon`. `--timestamp`
  takes `1:32`, `2:04:30`, `90`, `90s`, `2h30m15s`." No reactions, the queue is unchanged.
- **Private link refused.** Type `-p http://127.0.0.1/x`. A red "Failed to queue song"
  embed reads "That link leads to a private or local network address, so I won't open it."
  No `👍`; the queue and `now_playing` are unchanged. Type `-p --now http://127.0.0.1/x`.
  The same sentence comes under "Failed to play song now", and the live song keeps playing.
- **Link with a port.** Type `-p http://127.0.0.1:8080/x`. The same "Failed to queue song"
  refusal, which proves the port link was read as a link, not searched as text. Then type
  `-p https://www.youtube.com:443/watch?v=dQw4w9WgXcQ`. It is read as a YouTube link and
  queues like the plain link: `👍` and a card naming the video.
- **Paused play interrupts.** Type `-pause` (`⏸️`), then `-p https://youtu.be/dQw4w9WgXcQ`.
  The command gets `⏯️`, a card reads "Playing now: <title>" and "<paused song> was paused
  at `<pos>` and will resume from there.", and audio plays again. The queue's first entry
  has `"is_resume":true`, and `$V snap play-paused` shows ffmpeg children above 0.
- **Refusal.** With the user out of voice, type `-play test`. A red embed reads "You are
  not connected to a voice channel, you silly baka <username>". The bot adds no period; a
  username that ends in "." shows one.
  Nothing joins and the guild has no new Redis keys.
- **Proof.** Screenshot of the channel with each command and its embed or reaction. Run
  `$V snap play-after`. Keep `snap-…-play-started`, `snap-…-play-paused` and
  `snap-…-play-after`.

## Gotchas

- Made-for-kids and age-gated YouTube videos can fail extraction without the PO-token
  sidecar ("Failed to queue song"). Retry with another video. Under vmb, OTel is off, so
  error embeds have no trace-id footer; find the failure in `$V logs` as `play failed: …`.
- The Now Playing card is re-pinned (deleted and re-posted at the bottom) as songs change,
  so a message id you read earlier can vanish. Re-read the newest messages instead.
- A large playlist shows a live "reading" card for 30–120s. Poll up to 120s.
- A lookup past 6s posts "Still looking up <query> for @you…", and the bot deletes it when
  the song lands. It is not a reply.
- `--now` on a song with under 5s left does not park it; the card reads "<song> was nearly
  finished and will not resume." The 3:33 cold-start song can end mid-recipe: re-read
  `$V state` before asserting queue order.
- "Est. playing at" and "Estimated finish" are Discord timestamps in the viewer's own zone,
  sometimes prefixed `~`. Never compare them to a fixed zone.
- These are searched as words, not refused, so never type them: `localhost` or any host
  without a dot, and a link with no `/` after the host (`http://127.0.0.1:8080`).
- Never type a link to `127.0.0.1:4416`. That is the PO-token sidecar, which the extraction
  workers exempt from the guard. Use `127.0.0.1` for refusal steps, never a LAN address.
- Firing several `-play`s at once can hit "Too many `play` requests are still resolving in
  this server — try again in a moment." Send one at a time.
