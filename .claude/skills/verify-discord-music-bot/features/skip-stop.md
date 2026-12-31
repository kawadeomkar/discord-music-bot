# Skip and stop

`-skip` ends the current song so the next queued one starts; a paused song can be skipped
too, and skipping the last song leaves the bot idle in voice. `-stop` ends the session: it
stops the song, retires the Now Playing card and leaves voice. The queue is kept, a `--now`
resume entry included, so `-resume` picks it back up; the stopped song itself does not come
back, but it is recorded in `-history`.

## Sub-features

- `skip-playing` reacts `⏭` and the next queued song becomes Now Playing.
- `skip-paused` also posts "⏭ Skipped **<title>** — was paused at `<pos>`." for a paused
  song.
- `skip-last` skips the only song: the bot stays in voice, idle.
- `skip-idle` with nothing playing does nothing: no reaction, no reply.
- `stop-session` reacts `👋`, the bot leaves the voice channel, and the queue is kept.
- `stop-drops-song` keeps the queue (a `--now` resume entry too) but not the stopped song.

## How to get to it (user POV)

- Type `-skip` (alias `-sk`).
- Type `-stop` (alias `-st`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- A song is playing with at least three queued behind it (`-play` four times).
  `$V snap skip-before`.

- **Skip.** Type `-skip`. The command gets `⏭`. Within ~10s a new Now Playing card names
  what was queue #1. `$V snap skipped` shows that title in `now_playing` and in the state
  hash's `current_song`, with the queue one shorter.
- **Skip paused.** Type `-pause`, then `-skip`. The command gets `⏭` and a blue embed reads
  "⏭ Skipped **<title>** — was paused at `<pos>`.", naming the song that was paused. The
  next song starts playing, not paused, and `now_playing` names it.
- **Stop.** Type `-stop`. The command gets `👋`, the bot disappears from the voice channel
  row and the Now Playing card is gone (deleted, or its block stripped from the reply that
  carried it). `$V snap stopped` reads `## ffmpeg children: 0`; there is no `now_playing`
  key; the `guild:<id>:state` hash is gone (it holds only `volume` while a volume setting
  is in force). The `queue` list still holds the remaining
  song, and the newest `history` entry is the stopped song.
- **Back from stop.** Type `-resume`. The bot rejoins and a green "▶️ Resumed from queue"
  embed reads "Rejoined voice — **1** song from the previous session resumes now.", with a
  "Queued" field. The Now Playing card names the queued song, not the one `-stop` ended.
- **Skip the last song.** With that song playing and the queue empty, type `-skip`. The
  command gets `⏭` and no new card follows. The bot stays under the voice channel row;
  `$V snap skipped-last` shows no `now_playing` key, no `current_song` in the state hash
  but `voice_channel_id` still set, an empty queue and `## ffmpeg children: 0`.
- **Skip idle.** Type `-skip` again. No reaction and no reply; the state is unchanged.
- **Stop keeps a resume entry.** Type `-play never gonna give you up`, wait for its Now
  Playing card, then `-p --now https://youtu.be/dQw4w9WgXcQ` and wait for "Playing now".
  Type `-stop`. `$V snap stopped-resume` shows the queue's first entry with
  `"is_resume":true` and `"ts"` at the interrupt position, and no `now_playing` key. Type
  `-resume`: "Rejoined voice — **1** song …", and the interrupted song plays from about
  that position. Type `-stop` to end.
- **Proof.** Screenshot of skip → skip paused → stop → resume with the voice row visible,
  plus `snap-…-skipped`, `snap-…-stopped`, `snap-…-skipped-last` and
  `snap-…-stopped-resume`.

## Gotchas

- A song that ends, by `-skip` or by itself, leaves its Now Playing card in the channel as
  a record, its bar frozen. Read the newest card, not the first "Now playing" you find.
- Skipping the last song leaves the bot idle in voice until its idle timeout (5:00 by
  default, `-settings leave-when-idle`). That is not a stop.
- `-stop` while a playlist is still resolving also posts a red "Stopped" embed, "Play
  requests still resolving were dropped.", with an "N play requests dropped" field. That is
  correct, not an error.
- `-skip` or `-stop` from a user out of voice gets a red "You are not connected to a voice
  channel, you silly baka <name>". `-stop` with the bot already out of voice is silent.
- `-skip` deletes the parked song before it stops it, so a crash right after a skip does
  not bring the skipped song back. The crash window is milliseconds; this recipe cannot hit
  it, and `formal-guild-queue` is the proof. With Redis slow, `⏭` can lag up to ~1s.
