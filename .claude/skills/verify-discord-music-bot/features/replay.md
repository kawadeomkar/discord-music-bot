# Replay

`-replay` plays the last song that finished again from `0:00`. With a song live it
interrupts it, and the interrupted song resumes afterwards. With the bot in voice and
nothing live it plays next. With the bot out of voice it joins first. A song parked to
resume, or the live one, is passed over, so repeating `-replay` does not flip between two
songs.

## Sub-features

- `replay-live` interrupts the live song: "🔁 Replaying: <title>", with "<interrupted>
  will resume at `<pos>`".
- `replay-idle` plays the last finished song next when nothing is live.
- `replay-cold` joins voice, then plays it.
- `replay-nothing` refuses with an orange "There's no earlier song to replay." and hands
  back the cooldown.

## How to get to it (user POV)

- Type `-replay` (aliases `-rp`, `-previous`). One per server every 5 seconds; a refusal
  hands the cooldown back.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- At least one song has finished or been skipped since `$V up`: play two different videos
  and `-skip` the first (`play.md`, `skip-stop.md`). `-replay` passes over every song with
  the live or the parked song's link, so a finished copy of the live video does not count.
  `$V snap replay-before`.

- **Live.** With the second song playing, type `-replay`. The command gets `⏯️`, and a
  card reads "Replaying: <first song>", "Requested by: @<user>" and "<second song> will
  resume at `<pos>`". The Now Playing card switches to the first song, and its "Up next"
  names the second with "⏮ Resumes at `<pos>`". `$V snap replay-live` shows the first song in `now_playing` and a
  queue entry for the second with `"ts"` at the resume position.
- **Passed over.** Wait 5 seconds, then type `-replay` again. The live song and the
  parked one are both passed over, so with no third song played it refuses in orange:
  "There's no earlier song to replay." It never swaps the two.
- **Nothing.** On a fresh `$V up`, before any song has finished, type `-replay`. The
  orange embed reads "There's no earlier song to replay."
- **Proof.** Screenshot of the Replaying card and the Up next block, plus the snaps.

## Gotchas

- Out of voice, `-replay` answers with the voice refusal before it reads history.
- A song ended by `-skip` counts as finished. The loop records it a moment later, and
  `-replay` reads that pending play, so a `-replay` straight after a `-skip` still finds it.
- The 5-second cooldown is per server. A second `-replay` inside it gets discord.py's
  cooldown reply, not a replay.
