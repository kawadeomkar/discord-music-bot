# Now playing and volume

`-now` re-posts the live Now Playing card at the bottom of the channel: the song, its
progress bar, and while paused a second card saying where it stopped. With nothing playing
it says so. `-volume <0-100>` saves this server's playback level. It never changes the song
already playing: each song's level is fixed when the bot builds it, so the change lands on
the next song built. It is saved per server and survives restarts until
`-settings volume reset`.

## Sub-features

- `now-repin` re-hosts the live block as a new bot message at the bottom. The old card's
  message is deleted, or loses its block if a command reply held it. No reaction.
- `now-paused` shows the same block paused: both cards read "⏸️ Paused: <title>".
- `now-idle` replies "No songs are currently playing." when nothing plays.
- `volume-set` replies "Set volume to N% (usually takes effect two songs from now). It is
  saved for this server."
- `volume-refuse` covers a missing argument, a non-number and a value outside 0–100.
- `voice-gate`: both commands refuse an author out of voice.

## How to get to it (user POV)

- Type `-now` (aliases `-np`, `-rn`, `-nowplaying`).
- Type `-volume <0-100>` (aliases `-v`, `-vol`, `-sound`). There is no show form. Read the
  saved level with `-settings volume`, clear it with `-settings volume reset`.

## Driving it with Claude in Chrome + vmb

Preconditions:

- A song is playing (`play.md` "Cold start by search") with nothing queued, and the user is
  in the bot's voice channel.
- `$V snap now-volume-before`. Note whether `guild:<id>:config` has a `volume` field; on a
  fresh `$V up` it reads `(none)`. This decides the restore step.

- **Now.** Type `-now`. The command gets no reaction. The newest bot message is the block
  alone: "Now playing: <title>", a `m:ss` bar `m:ss` line, "Requester: [@<user>]  ·
  Estimated finish: <time>", fields "Channel", "Views", "Likes", footer "Avg Bitrate: … |
  Avg Sampling: … | Acodec: …". The previous card is gone. Type `-np`: same result.
  `$V state <guild>`: `now_playing` and `queue` unchanged.
- **Now, paused.** Type `-pause` (`⏸️`), then `-now`. Both embeds of the re-pinned block
  read "Paused: <title>". The second reads "Paused at: `m:ss / m:ss`" and "Paused by:
  [@<user>]", footer "Use -resume to pick this song back up.". Type `-resume` (`⏭️`).
- **Volume refusals.** Each reply is a red embed under the Now Playing block, and
  `guild:<id>:config` does not change.
  - `-volume` → "Missing argument: `volume`. Usage: `-volume <0-100>`".
  - `-vol loud` and `-vol 50%` → "Volume must be a number between 0 and 100".
  - `-vol 101` → "Volume must be between 0 and 100".
- **Baseline.** Type `-settings volume`. It reads "Current 100% (default)" and "Allowed
  0%–100%" when nothing is stored.
- **Set.** Type `-vol 50`. The reply holds the Now Playing block, then a blue embed: "Set
  volume to 50% (usually takes effect two songs from now). It is saved for this server."
  `$V snap volume-set`: `guild:<id>:config` holds `volume 0.5` and `writer_app_id`, and
  `guild:<id>:state` holds `volume 0.5`. The ffmpeg child's pid is the same as before: the
  live song was not rebuilt. `$V redis TTL guild:<id>:config` prints `-1`.
- **Next song.** Type `-p https://youtu.be/dQw4w9WgXcQ` (`👍`), then `-skip` (`⏭`). The
  new song gets a new ffmpeg pid. Ask the user whether it is clearly quieter than the
  first: it was built after the change.
- **Nothing playing.** Type `-skip` again. The bot stays in voice, idle. Type `-now`. An
  orange embed reads "No songs are currently playing.", with no block above it.
- **Restore.** If the before snap had no `volume`, type `-settings volume reset`. A blue
  embed reads "Volume is back to the default, 100%. It is saved for this server. Changed by
  @<user>.". If it had `volume X`, type `-volume <X×100>` instead. `-settings volume` then
  reads as in Baseline.
- **Proof.** Screenshots of both `-now` blocks, the refusals, the `-vol 50` reply and the
  restore reply. Keep `now-volume-before`, `volume-set` and `$V snap now-volume-after`, in
  which neither `config` nor `state` has a `volume`.

## Gotchas

- `-volume 100` is no restore when nothing was stored: it saves `volume 1.0`, and
  `-settings volume` then says "(set here)". Use `-settings volume reset`.
- The reset deletes only the volume fields. `writer_app_id` stays in `guild:<id>:config`.
- "Two songs from now" applies only when a song was already queued as the live one
  started. A song queued later is built when it starts, at the new level.
- `$V snap` cuts command lines at 200 characters, so FFmpeg's `-filter:a volume=…` never
  shows. At 100% there is no filter at all.
- Every `-volume` reply, refusals too, carries the block and becomes its host.
- Type `-now` only in `VERIFY_TEXT_CHANNEL_ID`. From another channel it moves the player's
  card there.
- `-now` posts a plain channel message, not a reply. Read the newest bot message.
