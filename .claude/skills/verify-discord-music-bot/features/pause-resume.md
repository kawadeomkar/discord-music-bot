# Pause and resume

`-pause` freezes the playing song where it is and re-pins the Now Playing card showing it
paused. `-resume` continues from the same point. Each has a distinct reply when there is
nothing to act on.

## Sub-features

- `pause-playing` pauses a playing song, adds `⏸️` to the command and re-pins the card as paused.
- `pause-already` replies "Already paused — `-resume` to carry on." to a second `-pause`.
- `pause-nothing` replies "No songs are currently playing." when idle.
- `resume-paused` resumes the paused song from its frozen position.
- `resume-playing` replies "Already playing — nothing is paused." while a song plays.
- `resume-idle` replies "Nothing is paused." when the bot is in voice with no song.

## How to get to it (user POV)

- Type `-pause` (alias `-po`).
- Type `-resume` (alias `-r`).

## Driving it with Claude in Chrome + vmb

Preconditions:

- A song is playing (`play.md` "Cold start by search" done). `$V snap pause-before`
  lists an `ffmpeg` child.

- **Pause.** Type `-pause`. The command message gets a `⏸️` reaction and the newest bot
  message is the Now Playing card showing "Paused at:" with a position.
- **Frozen.** Wait 5s and read the card again. The "Paused at:" position has not moved.
  Run `$V snap paused` to keep the guild `state` hash.
- **Pause again.** Type `-pause`. An orange embed says "Already paused — `-resume` to
  carry on."
- **Resume.** Type `-resume`. The command gets a `⏭️` reaction, the card's progress advances
  again, and a snap 5s later shows the position past the paused one.
- **Already playing.** Type `-resume` again. An orange embed says "Already playing — nothing
  is paused."
- **Proof.** Screenshot covering pause → already paused → resume, plus the `paused` and
  `pause-after` snaps.

## Gotchas

- `-resume` with the bot out of voice is a different feature: it rejoins and restores the
  saved queue.
- The paused card is a re-pin, so the old card's message disappears. Read the newest
  messages, not a saved id.
- A pause during the seconds between two songs replies "No songs are currently
  playing." even with a queue. Start the pause well inside a song.
