# Restart

`-restart` plays the live song again from `0:00` and keeps the queue behind it. The
restart is a fresh play: the interrupted play keeps its own history entry at the point it
reached, and the restart is recorded again when it ends. A paused song comes back playing.

## Sub-features

- `restart-playing` reacts `🔁` and posts a blue "🔁 Restarting **<title>** from `0:00` —
  was at `<pos>`.". The old Now Playing card is deleted and a new one starts at `0:00`.
- `restart-paused` does the same to a paused song, with `<pos>` the paused position, and
  the song comes back playing.
- `restart-cooldown` refuses in orange: "`restart` is on cooldown — try again in <N>s.",
  within 5 seconds of a restart. While one is still resolving: "A `restart` request is
  already running in this server."
- `restart-at-beginning` refuses in orange: "**<title>** is already at the beginning.", in
  the song's first second.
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
  "🔁 Restarting **<title>** from `0:00` — was at `<pos>`.". The old card goes and a new
  "Now playing: <title>" card starts at `0:0x`. Once that card is up, `$V snap restarted`
  shows the same title in `now_playing`, `current_song` with no `ts`, the queue unchanged,
  one new `history` entry for the interrupted play, and `## ffmpeg children: 2`: the
  restarted song and the queued song's stream, prefetched again.
- **Cooldown.** Within 5 seconds of the Restarting embed, type `-rs`. The reply's last
  embed, under the Now Playing block, is orange: "`restart` is on cooldown — try again in
  <N>s.". No reaction, and nothing changes in Redis.
- **Paused, by alias.** Once the restarted song is past `0:10`, type `-pause` (gets `⏸️`),
  then `-rs`. The command gets `🔁` and the blue embed reads "🔁 Restarting **<title>**
  from `0:00` — was at `<pos>`.", with `<pos>` the paused position. The new card's bar
  moves: the song plays, not paused. `$V snap restart-paused` shows the `state` hash with
  no `pause_start_epoch`, the same title in `now_playing`, and `## ffmpeg children: 2`.
- **Idle.** Type `-clear` (gets `🗑️`), `-stop` (gets `👋`, the bot leaves voice), then
  `-restart`. The orange embed reads "No songs are currently playing." `$V snap
  restart-after` shows no `now_playing` hash and an empty queue.
- **Proof.** Screenshot of the Restarting embed beside the reset progress bar, the paused
  restart, and the idle refusal, plus the snaps.

## Gotchas

- The DOM reader labels the `🔁` reaction "repeat".
- Out of voice, `-restart` answers with the red voice refusal ("You are not connected to a
  voice channel, you silly baka <name>").
- The `<pos>` in the reply is where the song was just before the copy was queued. It is
  not `0:00`.
- A restart unparks the song before it stops it: a snap taken between the reply and the
  new card can show no `now_playing` hash and no `current_song`. Poll for the new card,
  then snap.
- A restart that takes a while to load says so ("is taking a while to load…") and plays
  the copy once the current play ends. Slow extraction, not a failure.
- "is already at the beginning" fires only in a song's first second, and "still loading"
  only in the gap between songs. Typing cannot reach either reliably: report them
  unverified. The other `🔁` replies, "Couldn't load **<title>** again…", "…was taken out
  of the queue…" and "That song is no longer playing — nothing was restarted." are races
  with other commands, not steps.
- A song queued with `?t=` restarts from `0:00`, not its timestamp.
- This is the song restart, not the bot process restart (`$V restart`).
