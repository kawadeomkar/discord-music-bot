# Remove

`-remove` takes queued songs back out: by the link or text they were queued with, by a
song's own link however it was spelled, by a collection link, or by `-queue` position. It
never stops the live song; that is `-skip`'s job.

## Sub-features

- `remove-as-queued` removes what a request queued: "Removed N song(s) from the queue",
  matched "— the YouTube link you queued it with" (or "the search", "the SoundCloud
  link").
- `remove-item` removes a song by its own link in another spelling, matched "— that
  YouTube video, wherever it was queued from".
- `remove-collection` removes a playlist's songs by the playlist link. A removal of one
  song from a collection says how many are left and offers the link that removes them.
- `remove-pos` removes by `-queue` numbers: `--pos 2`, `--pos #3, #5`. The reply lists
  the positions removed, numbered as the queue stood when the command ran.
- `remove-refusals`: "No queued song…" for a link nothing matches; "Nothing removed: the
  queue has N songs, and #9 …" for a position past the end; "That's playing now;
  `-skip` stops it." for the live song.

## How to get to it (user POV)

- Type `-remove <link or search text>` (alias `-rm`).
- Type `-remove --pos <positions>`. `-remove` alone shows both forms.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- A song is playing with at least five queued behind it, one of them queued by link.
  `$V snap remove-before`.

- **As queued.** `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://youtu.be/dQw4w9WgXcQ`. The reply is "Removed 1 song from the queue",
  matched "— the YouTube link you queued it with". `$V state <guild>` no longer lists
  it.
- **Another spelling.** `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://www.youtube.com/watch?v=dQw4w9WgXcQ`. Removed 1 song, matched "— that
  YouTube video, wherever it was queued from".
- **Positions.** Type `-queue`, note #3 and #5, then `-remove --pos #3, #5`. The reply
  removes those two, and `-queue` shows the rest renumbered.
- **Past the end.** `-remove --pos 99`. The reply says nothing was removed and how many
  songs the queue holds. The queue is unchanged.
- **Live song.** `-remove` the link of the song that is playing. The reply ends "That's
  playing now; `-skip` stops it." and the song keeps playing.
- **Collection.** `-p <a playlist link>`, wait for the reading card to finish, then
  `-remove <that playlist link>`. Every song it queued goes; matched "— that playlist".
- **Proof.** Screenshot of each reply, plus `$V snap remove-after` with the queue as
  expected.

## Gotchas

- Positions are `-queue`'s numbers when the command runs. A song that started since you
  read `-queue` shifts them, which is why the reply restates the numbers it used.
- During a playlist load, a removal can reach songs not yet queued. The load drops them
  as they arrive, so the queue can read short for a moment.
- Spotify and SoundCloud short links (`spotify.link`, `on.soundcloud.com`) are resolved
  inside `-remove`, so they match what their full links queued.
