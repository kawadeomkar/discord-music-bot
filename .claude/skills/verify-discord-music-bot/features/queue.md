# Queue view

`-queue` lists the songs waiting to play after the current one, with each song's position,
duration and estimated start time, in the guild's configured timezone.

## Sub-features

- `queue-list` lists queued songs in play order, numbered from #1.
- `queue-eta` shows "Est. playing at" times in the guild timezone (default US/Pacific, `%Z` suffix).
- `queue-empty` shows an empty-queue state while a song plays with nothing behind it.

## How to get to it (user POV)

- Type `-queue` (alias `-q`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- A song is playing and at least two more are queued (`play.md` through "Front insert").
- `$V state <guild>` lists the queued entries for comparison.

- **List.** Type `-queue`. The "Queue" embed opens with "Songs: **N**" and lists the queued songs as #1, #2… in the same
  order as the `queue` list in `$V state <guild>`. Each row has a duration.
- **ETA.** Each row's estimated start is later than the one above it, and the time carries
  a zone suffix (`PST`/`PDT` unless the guild set `-settings timezone`). Row 1's time
  matches the Now Playing card's "Estimated finish": the walk starts from what is left of
  the live song. While it is paused, both move later with the clock and stay equal.
- **Empty.** Type `-skip` until one song is left playing, then `-queue`. The reply says
  "Songs: **0**" and "The queue is empty."
- **Proof.** Screenshot of the queue embed beside a `$V snap queue-after`.

## Gotchas

- Entries still resolving (a playlist being read) are not in the Redis queue yet. Wait
  for the reading card to finish before comparing.
- Times are guild-wide, not per viewer. A mismatch with your local clock is expected.
