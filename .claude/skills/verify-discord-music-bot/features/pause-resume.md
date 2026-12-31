# Pause and resume

`-pause` freezes the playing song where it is and re-pins the Now Playing block with a
second, orange "Paused" card naming the position, who paused it and when. `-resume`
continues from the same point and the paused card goes away. Each has a distinct reply when
there is nothing to act on, and `-resume` with the bot out of voice rejoins and plays the
queue a `-stop` kept.

## Sub-features

- `pause-playing` pauses a playing song, adds `⏸️` to the command and re-pins the block:
  both cards titled "⏸️ Paused: <title>", the second reading "Paused at: `m:ss / m:ss`",
  "Paused by: [@<user>]  ·  <time>  ·  <relative>" and "Use -resume to pick this song back
  up."
- `pause-already` replies "Already paused — `-resume` to carry on." to a second `-pause`.
- `pause-nothing` replies "No songs are currently playing." when idle.
- `resume-paused` resumes from the frozen position and adds `⏭️`; the title is "Now
  playing: <title>" again.
- `resume-playing` replies "Already playing — nothing is paused." while a song plays.
- `resume-idle` replies "Nothing is paused." when the bot is in voice with no song.
- `resume-rejoin` (bot out of voice, queue saved) joins and replies "Resumed from queue".
- `resume-nothing-saved` (bot out of voice, no queue) replies "Nothing to resume — no queue
  was left from a previous session. Use `-play` to start one." and stays out of voice.

## How to get to it (user POV)

- Type `-pause` (alias `-po`).
- Type `-resume` (alias `-r`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- A song is playing with nothing queued (`play.md` "Cold start by search" done).
  `$V snap pause-before` reads `## ffmpeg children: 1`.

- **Pause.** Type `-pause`. The command gets `⏸️`. The newest bot message holds two embeds
  reading "Paused: <title>": the card with its bar stopped, and an orange card with "Paused
  at: `m:ss / m:ss`", "Paused by: [@<you>]  ·  <clock time>  ·  <seconds ago>", and footer
  "Use -resume to pick this song back up." A dedicated previous card is gone; a reply that
  hosted the block keeps its own embeds.
- **Frozen.** Wait 5s and read again: "Paused at:" and the bar have not moved.
  `$V snap paused`: the guild `state` hash has `pause_start_epoch`, and
  `last_position_secs` matches "Paused at" to the second.
- **Pause again.** Type `-po`. The reply's last embed is orange: "Already paused —
  `-resume` to carry on.", with the two Paused cards above it.
- **Resume.** Type `-resume`. The command gets `⏭️`. A new message at the bottom shows "Now
  playing: <title>" with no paused card; the "Already paused" reply keeps only its notice.
  The bar moves on from the paused position within ~3s. `$V snap resumed` 5s later: no
  `pause_start_epoch`, `total_pause_seconds` > 0, `last_position_secs` past the paused one.
- **Already playing.** Type `-r`. Orange last embed: "Already playing — nothing is paused."
- **Rejoin.** Type `-p https://youtu.be/dQw4w9WgXcQ?t=43` (`👍`), then `-stop` (`👋`; the
  bot leaves the voice row). `$V state <guild>` shows one queued entry and no
  `current_song`. Type `-resume`. The command gets `👋`. In this order, the bot posts a
  green "Resumed from queue": "Rejoined voice — **1** song from the previous session
  resumes now." with fields "Last played", "Queued" "**1** song", "Runtime"; then
  "⏮ Resuming **<title>** at `<pos>`" when the entry is a resume; then "Ping - latency in
  ms"; then "Now playing: <title>". The bot is under the voice row.
- **Nothing saved.** With that song playing and nothing queued, type `-stop`, then
  `-resume`. Orange: "Nothing to resume — no queue was left from a previous session. Use
  `-play` to start one." The bot does not join.
- **Idle in voice.** Type `-join` (`👋`, "Ping - latency in ms"). Type `-pause`: orange "No
  songs are currently playing." Type `-resume`: orange "Nothing is paused." Type `-stop`,
  then `$V snap pause-after`.
- **Proof.** Screenshots of pause → already paused → resume, of the rejoin, and of the
  orange idle replies, plus the `pause-before`, `paused`, `resumed` and `pause-after` snaps.

## Gotchas

- Replies sent while a song is live carry the Now Playing block above their own embed.
  Assert on the reply's last embed.
- The pause re-pin deletes a dedicated old card. A reply that hosted the block keeps only
  its own embeds. Read the newest messages, not a saved id.
- `-resume` re-posts the card only when a reply hosts it. Straight after `-pause` it edits
  the paused card in place ~0.5s later, and no new message appears.
- In the seconds between two songs, `-pause` says "No songs are currently playing." and
  `-resume` says "Nothing is paused.", even with a queue. Pause well inside a song.
- The paused card's "Estimated finish" is not refreshed while paused; don't assert on it.
- With the user out of voice, both commands reply red "You are not connected to a voice
  channel, you silly baka <name>".
- A healthy run can't reach "Still loading this server's saved queue — try `-resume` again
  in a moment.", "Can't reach the queue store, …" or "A `resume` request is already running
  in this server."
- Only a crash brings the playing song back on `-resume` (`crash-resume.md`); `-stop` drops
  it.
