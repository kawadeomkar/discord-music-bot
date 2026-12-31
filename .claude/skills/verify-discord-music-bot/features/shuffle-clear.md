# Shuffle and clear

`-shuffle` puts the songs waiting in the queue in random order and leaves the live song
alone. It needs at least four entries. `-clear` (alias `-c`) removes every waiting song and
lists what it dropped. The live song keeps playing. Each reply carries the Now Playing
block, so its "Up next" card shows the new first song, or no card after a clear.

## Sub-features

- `shuffle-reorder` reorders the waiting entries. The Redis list and "Up next" follow the
  new order.
- `shuffle-too-few` refuses with fewer than four entries.
- `shuffle-resume-entry` moves a `--now` resume entry like any other, keeping its `ts`.
- `clear-queue` empties the queue and lists up to 10 dropped titles.
- `clear-empty` answers an already empty queue.
- `clear-dropped-requests` names `-play` requests that were still resolving.
  Timing-dependent, see Gotchas.
- `refuse-no-voice` refuses both commands when the author is not in voice.

## How to get to it (user POV)

- Type `-shuffle`.
- Type `-clear` or `-c`.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- A song is playing with nothing queued (`play.md` "Cold start by search").
- Queue only distinct songs, so the order can be told apart by title.

- **Too few.** Type `-p take on me a-ha`, then `-p africa toto`. Each gets `👍`. Type
  `-shuffle`. The bot posts "Please wait... shuffling", then "There must be at least 4
  songs to shuffle the queue". The command gets `🔀` even here, so assert on that text, not
  on a reaction. `$V state <guild>`:
  the `queue` list order is unchanged.
- **Shuffle.** Type `-p mr blue sky`, `-p bohemian rhapsody queen`,
  `-p september earth wind fire`. Wait for each one's `👍`. Run `$V snap shuffle-before`
  and note the `"title"` order of the five `queue` entries. Type `-shuffle`. The bot posts
  "Please wait... shuffling". The command gets `🔀`. The newest reply reads "Shuffled!"
  under the Now Playing block. `$V state <guild>`: the same five titles in another order,
  and `now_playing` unchanged. All five move, #1 included: the shuffle first takes back
  the song prefetched as #1. "Up next" names whichever song is #1 now. An identical order
  has odds 1/120: type `-shuffle` again, up to three tries in all. Three identical orders
  is a failure.
- **Queue agrees.** Type `-queue`. Rows #1–#5 match the Redis order.
- **Resume entry moves whole.** Type `-p --now never gonna give you up`. Read the
  interrupted song's `"is_resume":true` entry and its `"ts"` in `$V state <guild>`. Type
  `-shuffle`. That entry is still in the list with the same `"ts"`, at any position. If it
  lands first, "Up next" shows "⏮ Resumes at `<pos>`". Do not assert that it stays first.
- **Clear.** Note N, the number of `queue` entries. Type `-clear`. The command gets `🗑️`.
  A red embed is titled "Queue cleared — N songs removed" and lists "1: <title>",
  "2: <title>"…, at most 10 rows and then "...". The block above it has no "Up next" card.
  The live song keeps playing: the bot is still under the voice row and `now_playing` is
  unchanged. `$V state <guild>` prints `== guild:<id>:queue (none)`. The `state` hash
  still has `current_song`. A cleared resume entry adds the interrupted song to `history`.
- **Empty.** Type `-c`. An orange embed reads "The queue is already empty." and there is
  no reaction. Redis is unchanged.
- **Refusal.** With the user out of voice, type `-shuffle`, then `-clear`. Each gets a red
  "You are not connected to a voice channel, you silly baka <name>" and no "Please
  wait..." embed. Redis is unchanged.
- **Proof.** Screenshot of each command with its reply and reaction. Keep
  `snap-…-shuffle-before`, and take `$V snap shuffle-after` after the shuffle and
  `$V snap clear-after` after the clear.

## Gotchas

- The four-entry minimum counts what `-queue` shows, including the head the prefetch
  holds. Three queued songs are refused.
- `-shuffle` sent right as a new song starts, for example right after `-skip`, keeps the
  song about to start first: the loop's own claim is not shuffled. Wait for the new Now
  Playing card before shuffling.
- A song brought back by `vmb restart --crash` lives only in memory (`persisted=False`).
  It shows in `-queue` and is shuffled, but it is never in the Redis list. Compare against
  `-queue` then.
- A shuffle kills the prefetched song's FFmpeg and opens the stream for the new first
  song, so `## ffmpeg children:` can dip before it is back at 2. After `-clear` a
  finished prefetch keeps its child until the live song ends, so do not assert 1 right
  after the clear.
- A second `-shuffle` or `-clear` sent while one runs gets an orange "A `shuffle` request
  is already running in this server." (or `clear`).
- Right after `vmb up` or a restart, either command can answer "Still loading this
  server's saved queue — try again in a moment." Retry.
- `-clear` while a slow `-play` is still resolving: the title becomes "Cleared — N songs
  removed, 1 play request dropped", or "Cleared — 1 play request dropped" with "The queue
  was already empty.". A field "1 play request dropped" names the query. The request
  replies "Your play request was dropped — `-clear` ran while it was resolving." This
  depends on timing, so it is not a step.
