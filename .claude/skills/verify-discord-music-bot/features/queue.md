# Queue view

`-queue` lists the songs waiting to play after the current one, with each song's position,
duration and estimated start time. Start times are Discord timestamps, so each reader sees
them in their own time zone and clock format. While a song plays, the reply carries the Now
Playing block above the "Queue" embed.

## Sub-features

- `queue-list` lists queued songs in play order, numbered from `1`, under "Songs: **N**" and,
  when any length is known, "Total Duration: **…**" (`~` when one is unknown or Spotify's).
- `queue-eta` shows "Est. playing at" on every row as a viewer-local time with no zone
  suffix. Row 1 equals the Now Playing card's "Estimated finish" and "Up next"'s time.
- `queue-truncate` shows at most 10 rows (fewer if long titles pass 3,400 characters), then
  "*... and N more*". There is no paging.
- `queue-empty` shows "*The queue is empty.*" while a song plays with nothing behind it.
- `queue-refuse-no-voice` refuses with a red embed when the author is not in voice.

## How to get to it (user POV)

- Type `-queue` (alias `-q`). It takes no argument: `-q 2` shows the same list.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- A song is playing and at least two more are queued (`play.md` through "Front insert").
- `$V snap queue-before`; `$V state <guild>` lists the queued entries for comparison.

- **List.** Type `-queue`. The reply's last embed is "Queue"; above it sit "Now playing:
  <title>" and "Up next". It reads "Songs: N" and "Total Duration: …", then rows `1`, `2`…
  in the same order as the `queue` list in `$V state <guild>`. Each row reads
  `<n> <title> · <m:ss> · Est. playing at <time>`, with `<channel> · @<requester>` on the
  next line. The `?t=43` song adds "starts at 0:43", and a resume entry adds "⏮ resumes at
  <m:ss>".
- **ETA.** Each row's time is not earlier than the one above it. The text is a bare clock
  time in the Chrome machine's zone and 12/24-hour format (e.g. `4:20 PM`), with no
  `PST`/`PDT` suffix. Row 1's time equals the Now Playing card's "Estimated
  finish" and "Up next"'s "Est. playing at" in the same reply: the walk starts from what is
  left of the live song. Row 2 is row 1 plus row 1's length, less its start offset.
- **Paused.** Type `-pause` (`⏸️`), wait two minutes, type `-q`. The top card reads "Paused:
  <title>" with a "Paused at:" card under it. "Estimated finish" and row 1 have both moved
  about two minutes later and still match. Type `-resume` (`⏭`). The `now_playing` hash
  names the same song throughout.
- **Many entries.** Type
  `-p https://www.youtube.com/playlist?list=PLlaN88a7y2_qSLH3pLiQIQ6isY_DZTtdg` and wait for
  "Queued playlist — 11 songs" (poll up to 120s). With N songs queued before, type `-q`. It
  reads "Songs: <N+11>", rows `1` through `10`, then "... and <N+1> more" (fewer rows and a
  larger count if titles pass the character budget). `$V state` shows N+11 queue entries.
- **Empty.** Type `-clear`. The command gets `🗑️` and "Queue cleared — <N+11> songs
  removed", with rows `1:` to `10:` and then "...". Cleared resume entries are written to
  `history`; plain queued songs are not.
  Type `-queue`. The Queue embed reads "Songs: 0" and "The queue is empty." with no "Total
  Duration" line, and there is no "Up next" card above it. `$V state` shows no `queue` list
  and the `now_playing` hash still present.
- **Refusal.** With the user out of voice, type `-q`. A red embed reads "You are not
  connected to a voice channel, you silly baka <name>".
- **Proof.** Screenshots of the List, Paused, Many-entries and Empty replies, each with its
  typed command, beside `$V snap queue-after`.

## Gotchas

- Times are per viewer: they follow the Chrome machine's zone and clock format, not any
  server setting. Check them against that machine's clock. `-settings timezone` no longer
  exists; it answers "There's no setting by that name…".
- Times show minutes only, so row 1 and "Estimated finish" can differ by one minute when the
  reply lands on a minute boundary. Send `-q` again before calling it a failure.
- A time a day or more away also shows its date. A `~` before a time means an earlier
  length is unknown or Spotify's estimate; it carries down every later row.
- Entries still resolving (a playlist being read) are not in the Redis queue yet. Wait
  for the reading card to finish before comparing. An unresolved Spotify track lists as its
  search text and "resolving...".
- Each reply takes over the Now Playing block, so the previous message loses it. Re-read the
  newest message.
- "Bot is already being used in channel <name>" needs the bot in a second voice channel;
  it cannot be driven with one voice channel.
