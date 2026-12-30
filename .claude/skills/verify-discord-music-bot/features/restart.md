# Restart

`-restart` plays the live song again from `0:00` and keeps the queue behind it. The
restart is a fresh play: it is recorded in history like any other.

## Sub-features

- `restart-playing` reacts `🔁` and posts a blue "🔁 Restarting **<title>** from `0:00` —
  was at `<pos>`.".
- `restart-at-beginning` refuses in orange: "**<title>** is already at the beginning.",
  in the song's first second.
- `restart-idle` refuses in orange: "No songs are currently playing.", or "The next song
  is still loading, so there is nothing to restart yet." between songs.

## How to get to it (user POV)

- Type `-restart` (alias `-rs`). One per server every 5 seconds; a refusal hands the
  cooldown back.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- A song has played for at least 20 seconds, with one queued behind it (`play.md`).
  `$V snap restart-before`.

- **Restart.** Type `-restart`. The command gets `🔁`, and a blue embed reads
  "🔁 Restarting **<title>** from `0:00` — was at `<pos>`.". The Now Playing card shows
  the song from `0:0x` again, and `$V snap restarted` shows the same title in `now_playing`, the
  queue unchanged and `## ffmpeg children: 2`: the song and the queued one's prefetched
  stream, both started again.
- **Idle.** Type `-stop`, then `-restart`. The orange embed reads "No songs are currently
  playing."
- **Proof.** Screenshot of the Restarting embed beside the reset progress bar, plus the
  snaps.

## Gotchas

- Out of voice, `-restart` answers with the voice refusal.
- The `<pos>` in the reply is where the song was when the command ran. It is not
  `0:00`.
- A restart that takes a while to load says so ("is taking a while to load…") and plays
  the copy once the current play ends. Slow extraction, not a failure.
