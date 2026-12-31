# Jump

`-jump N` skips straight to the song at position N in `-queue`. The song playing and every
queued song before N are skipped. The queued ones are removed for good, and the reply lists
them by the positions they held. Song N plays now. `-jump 1` skips just the live song. A
paused song can be jumped from. A position that is missing, not a number, below 1 or past
the end of the queue is refused before anything moves.

## Sub-features

- `jump-to-position` gets a blue embed "⏭ Skipped **<live>** and N queued songs —
  **<target>** plays now." with a "Removed from the queue" field of `#<pos>: <title>` rows.
  No reaction.
- `jump-one` (`-jump 1`) reads "⏭ Skipped **<live>** — **<next>** plays now." with no
  field. It works on a paused song too, and the next song plays unpaused.
- `jump-usage`: a missing argument, `0`, `-1`, `x`, `2.5` or `#2` gets the red usage text
  "`-jump <position>` takes a number `-queue` shows — e.g. `-jump 3` skips the song playing
  and the two queued before #3, so #3 plays now."
- `jump-past-end`: "Nothing skipped: the queue has N songs, and #M is past the end." (red).
  An empty queue reads "the queue has 0 songs, and #1".
- `jump-nothing-playing`: "Nothing is playing to jump from. `-remove --pos` drops queued
  songs without skipping one." (red).

## How to get to it (user POV)

- Type `-jump <position>` (alias `-j`), using a row number from `-queue`.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user listed under the voice channel row.
- Song A is playing, with four different videos B, C, D and E queued behind it, e.g.
  `-p never gonna give you up`, then `-p rick astley together forever`,
  `-p rick astley cry for help`, `-p rick astley whenever you need somebody`,
  `-p rick astley she wants to dance with me`.
- Type `-queue` and note rows 1 to 4. `$V snap jump-before`.

- **Usage.** Type `-jump`, then `-jump x`, `-jump 0` and `-jump #2`. Each gets the red usage
  embed, which reads "`-jump <position>` takes a number `-queue` shows — e.g. `-jump 3`
  skips the song playing and the two queued before #3, so #3 plays now." No reaction. A keeps playing and
  `$V state <guild>` still lists four queue entries.
- **Past the end.** Type `-jump 99`. A red embed reads "Nothing skipped: the queue has 4
  songs, and #99 is past the end." The queue is unchanged, and `$V logs` has no `-jump:`
  line for it.
- **Jump.** Type `-jump 3`. A blue embed reads "Skipped A and 2 queued songs — D plays
  now." A "Removed from the queue" field reads `#1: B` and `#2: C`. No reaction. Within
  ~10s the Now Playing block shows D. `$V snap jumped`: `now_playing` names D; the `queue`
  list holds only E; the first `history` entry is A; B and C appear in neither list;
  `## ffmpeg children:` is above 0. The log has `-jump: position=3, removed=2,
  missing=False, starting=False, prefetch_settled=…`.
- **Jump from paused.** Type `-pause` (gets `⏸️`), then `-j 1`. A blue embed reads "Skipped
  D — E plays now." with no field. E plays and its progress bar moves. `$V state <guild>`:
  `now_playing` names E, the `queue` list is empty, and the first `history` entry is D.
- **Empty queue.** Type `-jump 1`. A red embed reads "Nothing skipped: the queue has 0
  songs, and #1 is past the end." E keeps playing.
- **Nothing playing.** Type `-skip` (gets `⏭`). The bot stays idle in voice with no
  `now_playing` hash. Type `-jump 1`. A red embed reads "Nothing is playing to jump from.
  -remove --pos drops queued songs without skipping one." Nothing starts.
- **Proof.** Screenshots of the usage, past-the-end, jump, paused-jump and nothing-playing
  replies. Keep `$V snap jump-before`, `jumped` and `jump-after`. Type `-stop` to finish.

## Gotchas

- `-jump` answers with an embed only, never a reaction. Assert on the words; `innerText`
  drops the `⏭` and the bold markers.
- `-jump #3` and `-jump 3,` are refused with the usage text, although `-remove --pos #3, #5`
  accepts both. `-jump 3 5` silently jumps to 3: the extra argument is ignored.
- Positions are counted when the command runs, the same way as `-queue`, including the song
  being prefetched as #1. A song that ended since you read `-queue` shifts them.
- A paused `-jump` posts no "was paused at" line, unlike `-skip`.
- Race replies, not steps: "Skipped N queued songs — **X** plays next." (the song ended
  mid-jump), orange "…but #1 is starting now; `-skip` once it plays." (the loop held #1
  between songs), "A `jump` request is already running in this server." (a double-tap),
  and "Still loading this server's saved queue — try again in a moment." (right after a
  restart). Report them only if seen.
- Voice gate: out of voice gets "You are not connected to a voice channel, you silly baka
  <name>".
- Use `-skip` on the last song for "nothing playing", not `-jump` after `-stop`: after a
  stop the command builds a fresh player first.
