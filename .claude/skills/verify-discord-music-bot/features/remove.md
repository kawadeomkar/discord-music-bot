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
- A song is playing with at least five different videos queued behind it (searches such
  as `-p rick astley cry for help`); copies of one video match each other's links.
  `$V snap remove-before`.
- Each `-remove` reply is followed by the Now Playing card carrying the queue as it now
  stands.

- **As queued.** `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://youtu.be/dQw4w9WgXcQ`. The reply is "Removed 1 song from the queue",
  matched "— the YouTube link you queued it with". `$V state <guild>` no longer lists
  it.
- **Another spelling.** `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://www.youtube.com/watch?v=dQw4w9WgXcQ`. Removed 1 song, matched "— that
  YouTube video, wherever it was queued from".
- **Positions.** Type `-queue`, note #3 and #5, then `-remove --pos #3, #5`. The reply
  reads "Removed 2 songs from the queue" and names `#3` and `#5` by title; the queue under
  it shows the rest renumbered.
- **Past the end.** `-remove --pos 99`. The reply reads "Nothing removed: the queue has N
  songs, and #99 is past the end." The queue is unchanged.
- **Live song.** `-remove` the link of the song that is playing (`webpage_url` in the
  `now_playing` hash). The reply reads "No queued song is that YouTube video: <link>" and
  ends "That's playing now; `-skip` stops it." The song keeps playing.
- **Collection.** `-p https://www.youtube.com/playlist?list=PLlaN88a7y2_qSLH3pLiQIQ6isY_DZTtdg`
  ("Queued playlist — 11 songs"), then `-remove` the same link: all 11 go, matched "— the
  YouTube link you queued them with". Queue it again and `-remove` it without the `www.`:
  all 11 go, matched "— that playlist".
- **Proof.** Screenshot of each reply, plus `$V snap remove-after` with the queue as
  expected.

## Gotchas

- "Matched" names the strongest tier: the text exactly as queued outranks the playlist it
  names, so "— that playlist" needs another spelling of the link.
- Positions are `-queue`'s numbers when the command runs. A song that started since you
  read `-queue` shifts them, which is why the reply restates the numbers it used.
- During a playlist load, a removal can reach songs not yet queued. The load drops them
  as they arrive, so the queue can read short for a moment.
- Spotify and SoundCloud short links (`spotify.link`, `on.soundcloud.com`) are resolved
  inside `-remove`, so they match what their full links queued.
