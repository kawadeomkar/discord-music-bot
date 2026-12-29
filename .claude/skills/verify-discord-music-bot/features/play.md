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
  the same title, and the snap reads `## ffmpeg children: 1`. Both are required.
- **Queue behind.** Type `-p https://youtu.be/dQw4w9WgXcQ?t=43`. The command gets `👍`
  and no card of its own: the song is next in line, so the bot re-posts the Now Playing
  card with an "Up next" block that names it, with "Starts at 0:43" and "Est. playing
  at". `$V state <guild>` shows one entry in the `queue` list, with `"ts":43`. A song
  queued behind another waiting one gets "Queued song — #N" instead.
- **Front insert.** Type `-p --next never gonna give you up`. The reply places it at #1.
  The queue list now has two entries, with this one first.
- **Interrupt.** Type `-p --now https://youtu.be/dQw4w9WgXcQ`. The Now Playing block
  switches to it. Snap shows the new title in `now_playing`, and the interrupted song is
  parked at the front of the queue as a resume entry.
- **Refusal.** Ask the user to leave voice, then type `-play test`. A red embed says
  "You are not connected to a voice channel…". Nothing joins and the queue is unchanged.
  Skip this step if the user prefers to stay in voice, and report it as unverified.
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
