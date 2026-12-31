# Crash resume

When the bot dies mid-song (a deploy kills the container; no shutdown code runs), it comes
back by itself. It rejoins the voice channel it was in, posts "⏮ Resuming **<title>** at
`<pos>`", and plays the rest of the song from where it was cut. The songs queued behind it
follow in the same order. Nobody types anything.

## Sub-features

- `crash-resume-midsong`: killed after at least one 3s heartbeat. The song comes back as a
  resume (`is_resume`) from the last recorded position.
- `crash-resume-queue`: the saved queue returns behind it, in order. The Redis list is
  untouched: the resumed head was never on it.
- `crash-resume-too-early`: killed in the song's first ~3s, before any heartbeat. It comes
  back as a plain start, with no notice for a song from `0:00`. Not driven.
- `crash-resume-channel-gone`: the voice or text channel was deleted meanwhile. Not driven.

## How to get to it (user POV)

- Nothing to type. The operator deploys, or the process crashes. Locally,
  `$V restart --crash` does the same.
- The user sees the bot drop out of voice and come back Deafened, then the blue
  "⏮ Resuming …" notice and a fresh "Now playing: <title>" card.
- If the bot does not come back, `-resume` joins the author's channel and plays the saved
  queue.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- `$V snap crash-before`.

- **Play and queue.** Type `-play never gonna give you up`, then
  `-p https://youtu.be/dQw4w9WgXcQ?t=43`, then `-p take on me` (replies as in `play.md`).
  `$V state <guild>` shows two `queue` entries in that order.
- **Let it play.** Wait until the card reads past `0:30`. Stop before `2:50`: the song is
  3:33, and a position past duration − 10 is capped.
  - Run `$V redis HGET guild:<guild>:state last_position_secs` twice, 3s+ apart. It grows
    by ~3 each tick.
  - `$V snap crash-playing`. `current_song` holds the title with `"is_resume":false`.
    `voice_channel_id` and `text_channel_id` are set.
- **Kill.** Read `last_position_secs` once more and call it P. At once run
  `$V restart --crash`. It prints `vmb: bot stopped (--crash); …`, then READY. Type nothing
  from here until the next step's card is up.
- **Right after READY.** `$V snap crash-ready`. The park may be the old one, absent
  (between the restore and the replay) or the new one. The `queue` list must still hold
  both entries in order.
- **Rejoin and resume.** Poll the channel for up to 60s, starting at the kill.
  - The bot is listed under the voice row, Deafened.
  - A blue embed reads "⏮ Resuming **<title>** at `<pos>`".
  - Then a new "Now playing: <title>" card whose "Up next" names the `?t=43` song.
  - `<pos>` lies in [int(P), int(P)+4] seconds and matches the
    `Computed recovery position <pos>s` line in `$V logs 200`, give or take a second.
  - "Starting song at …" here, instead of "Resuming", is a regression.
- **State once playing.** `$V snap crash-resumed`.
  - `current_song` holds the same title with `"is_resume":true`.
  - `last_position_secs` climbs from `<pos>`, and `now_playing` names the title.
  - `queue` still holds two entries, in order.
  - `$V redis EXISTS lock:guild:<guild>:recovery` prints `0`.
  - `$V logs 200` shows `Re-queued crashed song '<title>'`, `Restored 2 queued songs for
    guild <guild>` and `Restored guild <guild> in #<text> / <voice>`.
- **Order survives.** Type `-queue`. It lists the `?t=43` song, then `take on me`.
- **Proof.** One screenshot of the Resuming notice under the new card, with the bot under
  the voice row. Keep `crash-playing`, `crash-ready` and `crash-resumed`, and `bot.log.<n>`
  (copied on `down`). Then type `-clear` and `-stop`.

## Gotchas

- Plain `$V restart` (SIGINT) runs `close()`. Its voice teardown can end the song and clear
  the stored channels, so the bot may stay out of voice. It proves nothing about resume.
- A kill in the first ~3s comes back as a plain start, with no Resuming notice. Let it
  play.
- Do not type during the window. Messages sent while the process is down are never seen.
  A `-play` between READY and the rejoin races the restore.
- Do not run a second `restart --crash` before the new card is up. Between the restore and
  the replay, the song lives only in memory.
- The bot rejoins the channel it was in, not the user's.
- The card from before the kill may stay in the channel, frozen at the kill position. Read
  the newest card.
- No rejoin within 60s: grep `$V logs` for `Could not rejoin voice` or `Recovery skipped`.
  Then type `-resume`, and report the auto-rejoin as unverified.
