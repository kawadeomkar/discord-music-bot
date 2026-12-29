# Play a song

`-play` takes a search phrase or a YouTube/Spotify/SoundCloud link, joins the user's voice
channel if the bot is not connected, starts the song, and pins a Now Playing card in the
channel. A song sent while another plays is queued behind it with its position.

## Sub-features

- `play-search` resolves plain words to a YouTube result and starts it.
- `play-link` starts a direct YouTube link, honoring `?t=` as the start offset.
- `play-join` connects to the author's voice channel on a cold start.
- `play-queue-behind` queues a second song: next in line, it becomes the Now Playing
  card's "Up next" block; further back, it gets its own "Queued song — #N" card.
- `play-now` (`-p --now`) interrupts and later resumes the interrupted song.
- `play-next` (`-p --next`) queues at the front without interrupting.
- `play-refuse-no-voice` refuses with a red embed when the author is not in voice.

## How to get to it (user POV)

- Type `-play <words or link>` (aliases `-p`, `-sing`).
- Type `-p --now <…>` or `-playnow <…>` (`-pn`), and `-p --next <…>` or `-playnext <…>` (`-pnx`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- `$V snap play-before` shows no `now_playing` hash for the guild.

- **Cold start by search.** Type `-play never gonna give you up`. Within ~20s (first play
  after launch warms the yt-dlp pool; 7s on 2026-12-27) the bot appears under the voice
  channel row, marked Deafened. The command gets `👋` and `👍`, the bot first posts
  "Ping - latency in ms" (the `-join` it ran), then the "Now playing: <title>" card with a
  progress bar.
- **Playback is real.** Run `$V snap play-started`. The guild's `now_playing` hash names
  the same title, and the snap reads `## ffmpeg children: 1`. Both are required. The count
  is 1 only while nothing is queued: the prefetch opens the next song's stream ahead, which
  adds a child.
- **Queue behind.** Type `-p https://youtu.be/dQw4w9WgXcQ?t=43`. The command gets `👍`
  and no card of its own: the song is next in line, so the bot re-posts the Now Playing
  card with an "Up next" block that names it, with "Starts at 0:43" and "Est. playing
  at". `$V state <guild>` shows one entry in the `queue` list, with `"ts":43`. A song
  queued behind another waiting one gets "Queued song — #N" instead.
- **Front insert.** Type `-p --next never gonna give you up`. The command gets `👍` and the
  reply reads "Playing next: <title>", "Plays after <live song>.", under an "Up next" block
  that now names it. The queue list has two entries, with this one first.
- **Interrupt.** Type `-p --now https://youtu.be/dQw4w9WgXcQ`. The command gets `⏯️`, a
  card reads "Playing now: <title>" and "<interrupted song> will resume at `<pos>`.", and
  the Now Playing block switches to it with "⏮ Resumes at <pos>" under Up next. The queue's
  first entry is the interrupted song with `"is_resume":true` and `"ts"` at `<pos>`.
- **Refusal.** With the user out of voice, type `-play test`. A red embed reads "You are
  not connected to a voice channel, you silly baka <name>." Nothing joins and the guild has
  no Redis keys. Cheapest before the user joins; otherwise ask them to leave, or skip the
  step and report it as unverified.
- **Proof.** Screenshot of the channel with each command and its embed. Keep
  `snap-…-play-started` and `snap-…-play-after`.

## Gotchas

- Made-for-kids and age-gated YouTube videos can fail extraction without the PO-token
  sidecar ("Failed to queue song" with a trace-id footer). Retry with another video. The
  footer's trace id is in `$V logs` as `trace_id`.
- The Now Playing card is re-pinned (deleted and re-posted at the bottom) as songs change,
  so a message id you read earlier can vanish. Re-read the newest messages instead.
- A large playlist shows a live "reading" card for 30–120s. Poll up to 120s.
- `--now` on a song that is nearly over does not park it. Use a song with time left.
