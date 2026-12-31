# Remove

`-remove` takes queued songs back out. It matches by the link or text they were queued
with, by a song's own link however it was spelled, by a collection link, or by `-queue`
position. It never stops the live song; that is `-skip`'s job. A removal gets 🗑️ on the
command, a "Removed N song(s) from the queue" embed, then the queue as it now stands.

## Sub-features

- `remove-usage`: `-remove` alone shows both forms.
- `remove-as-queued` removes what a request queued. Matched "— the YouTube link you queued
  it with" (or "— the search you queued it with"). Searches compare case-insensitively.
- `remove-item` removes a song by its own link in another spelling, including a link with a
  port (`youtube.com:443/…`). Matched "— that YouTube video, wherever it was queued from".
- `remove-item-in-collection`: a song link carrying `&list=` takes only that track.
  Matched "— that song from the playlist", plus "N more from that playlist are still
  queued — `-remove <link>` removes them all."
- `remove-collection` removes a playlist's songs by another spelling of the playlist link.
  Matched "— that playlist".
- `remove-pos` removes by `-queue` numbers: `--pos 2`, `--pos #3, #5`. The reply lists
  `#N: <title>` per song, numbered as the queue stood when the command ran.
- `remove-refusals`: no match, past the end, the live song, a one-dash flag, and the
  `--pos` usage reply.

## How to get to it (user POV)

- Type `-remove <link or search text>` (alias `-rm`). A quoted search is unquoted first.
- Type `-remove --pos <positions>`. `-remove` alone shows both forms.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- A song that is NOT `dQw4w9WgXcQ` (Never Gonna Give You Up) is playing. At least six
  different videos are queued behind it by search, one of them `-p rick astley cry for
  help`, and none of them `dQw4w9WgXcQ`. Copies of one video match each other's links.
  `$V snap remove-before`.
- A removal posts the "Removed …" embed, puts 🗑️ on the command, then posts a message
  ending in a "Queue" embed (`Songs: **N**`). A refusal is one embed with no reaction and
  no Queue embed, and Redis is unchanged.

- **Usage.** Type `-remove`. A blue embed reads "`-remove <link or search text>` — removes
  every queued song that matches. …" and "`-remove --pos <positions>` — removes the songs at
  those positions in `-queue`, as the queue stands when you send it."
- **Refusals.** Type each of these. `$V state <guild>` stays the same throughout.
  - `-remove 3`: red, "No queued song was asked for with: 3", then "To remove by position:
    `-remove --pos 3`."
  - `-remove -pos 3`: orange, "Did you mean `--pos`? Options take two dashes."
  - `-remove --pos abc`: red, "`-remove --pos <positions>` takes the numbers `-queue`
    shows, separated by spaces or commas — e.g. `-remove --pos 3` or `-remove --pos 3, 5`."
  - `-remove http://192.168.1.10:8096/song`: red, "No queued song is that link:
    http://192.168.1.10:8096/song". It is matched as a link and never fetched.
- **Search as queued.** Type `-remove Rick Astley Cry For Help`. The reply is "Removed 1
  song from the queue", Matched "Rick Astley Cry For Help — the search you queued it with".
  `$V state <guild>` no longer lists it.
- **As queued.** Type `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://youtu.be/dQw4w9WgXcQ`. The reply is "Removed 1 song from the queue",
  Matched "— the YouTube link you queued it with".
- **Another spelling.** Type `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://www.youtube.com/watch?v=dQw4w9WgXcQ`. One song is removed, Matched
  "— that YouTube video, wherever it was queued from".
- **Link with a port.** Type `-p https://youtu.be/dQw4w9WgXcQ`, then
  `-remove https://www.youtube.com:443/watch?v=dQw4w9WgXcQ`. One song is removed, Matched
  "… — that YouTube video, wherever it was queued from".
- **Positions.** Type `-queue` and note #3 and #5, then type `-remove --pos #3, #5`. The
  reply reads "Removed 2 songs from the queue" with "Positions are the queue's numbers when
  the command ran." Its "Songs" field reads `#3: <title>` and `#5: <title>`. The Queue under
  it shows the rest renumbered.
- **Past the end.** Type `-remove --pos 99`. A red reply reads "Nothing removed: the queue
  has N songs, and #99 is past the end." and the Queue embed follows. Then type
  `-remove --pos 2, 99`: the same reply, and #2 stays.
- **Live song.** Read `webpage_url` from the `now_playing` hash in `$V state <guild>`, then
  type `-remove <that link>`. An orange reply reads "No queued song is that YouTube video:
  <link>" and ends "That's playing now; `-skip` stops it." There is no 🗑️, and the song
  keeps playing.
- **Collection.** Type
  `-p https://www.youtube.com/playlist?list=PLlaN88a7y2_qSLH3pLiQIQ6isY_DZTtdg`. The reply
  is "Queued playlist — 11 songs".
  - Take one track's `webpage_url` from `$V state <guild>` and type
    `-remove <that url>&list=PLlaN88a7y2_qSLH3pLiQIQ6isY_DZTtdg`. One song is removed,
    Matched "— that song from the playlist". The description reads "10 more from that
    playlist are still queued — `-remove https://youtube.com/playlist?list=…` removes them
    all."
  - Type that offered command. The 10 go, Matched "— that playlist".
  - Queue the playlist again, then `-remove` the exact link you pasted. All 11 go, Matched
    "— the YouTube link you queued them with".
- **Proof.** Screenshot of each reply with its command and 🗑️, plus `$V snap remove-after`
  showing the queue as expected.

## Gotchas

- Discord renders reactions only on messages in view, and `🗑️` lands after the Queue
  message. The DOM reader returns no reaction for a command scrolled off: confirm `🗑️` on a
  screenshot.
- "Matched" names the strongest tier. The text exactly as queued outranks the playlist it
  names, so "— that playlist" needs another spelling of the link.
- Positions are `-queue`'s numbers when the command runs. A song that started since you
  read `-queue` shifts them, which is why the reply restates the numbers it used. One
  position past the end removes nothing at all.
- Only in the instant a song starts do you get "#1 is starting now; `-skip` once it plays."
  or, by link, "That song is starting now; `-skip` once it plays." Neither can be driven on
  purpose.
- A `-play` still resolving is dropped whole if it matches at the removal's tier. The reply
  says "Stopped 1 request that was still loading." or carries a "1 play request dropped"
  field, and the `-play` answers "Your play request was dropped — `-remove` ran while it was
  resolving." A song link never drops a playlist that is still loading.
- Spotify and SoundCloud short links (`spotify.link`, `on.soundcloud.com`) are resolved
  inside `-remove`, so they match what their full links queued. This is the only request
  `-remove` makes.
- The voice gate applies to every form, `-remove` alone included.
- Right after `$V up` with a saved queue: "Still loading this server's saved queue — try
  again in a moment."
