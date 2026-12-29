# Skip and stop

`-skip` ends the current song so the next queued one starts. `-stop` ends the session: it
stops the song, retires the Now Playing card and leaves voice, and keeps the queue.

## Sub-features

- `skip-playing` reacts `⏭` and the next queued song becomes Now Playing.
- `skip-paused` also posts "⏭ Skipped **<title>** — was paused at `<pos>`." for a paused song.
- `stop-session` reacts `👋`, the bot leaves the voice channel, and the queue is kept.

## How to get to it (user POV)

- Type `-skip` (alias `-sk`).
- Type `-stop` (alias `-st`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- A song is playing with at least one queued behind it. `$V snap skip-before`.

- **Skip.** Type `-skip`. The command gets `⏭`. Within ~10s the Now Playing block shows
  what was queue #1, and `$V snap skipped` shows that title in `now_playing` with the
  queue one shorter.
- **Skip paused.** Type `-pause`, then `-skip`. A blue embed reads "⏭ Skipped **<title>** —
  was paused at `<pos>`.", naming the song that was paused.
- **Stop.** Type `-stop`. The command gets `👋`, the bot disappears from the voice channel
  row, and `$V snap stopped` reads `## ffmpeg children: 0`. The `queue` list still holds what
  was queued.
- **Proof.** Screenshot of skip → stop with the voice row visible, plus the snaps.

## Gotchas

- Skipping the last song leaves the bot idle in voice until its idle timeout. That is not
  a stop.
- `-stop` while a playlist is still resolving also posts a red "Stopped" embed listing
  the dropped requests. That is correct, not an error.
