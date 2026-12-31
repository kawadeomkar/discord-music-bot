# History

`-history` (alias `-h`) lists the songs this server already played, newest first: one blue
embed per song, titled "1. <title>", with its link and "<played> / <length> · requested by
@<user> · <date and time>". The time is a Discord timestamp, so each viewer sees it in
their own time zone. It shows 10 by default; `--limit N` takes 1 to 50, all the bot keeps.
A song counts once it ends, is skipped, stopped or jumped past; the song playing now does
not. History survives a bot restart. The user must be in voice, as for `-queue`.

## Sub-features

- `history-empty`: orange "No songs have been played yet." while nothing has ended.
- `history-list`: newest first by start time, numbered from 1, at most 8 embeds per
  message.
- `history-limit`: `--limit N`, 1 to 50. Outside that: red "--limit must be between 1 and
  50". Not a number: red "Invalid flags: Could not convert to 'int' for flag 'limit'".
- `history-what-counts`: skip, stop, jump and a natural end each record one entry. A song
  interrupted by `--now` or `-replay` records once, when its rest ends.
- `history-local-time`: `<t:…:f>`, shown in each viewer's own time zone.

## How to get to it (user POV)

- Type `-history` or `-h`, optionally `--limit N` (a space before N, not `=`).
- Type `-help history` or `-h --help` for its help card.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user under the voice channel row.
- A fresh `$V up` with no `-play` yet. `$V snap history-before` shows
  `== guild:<id>:history (none)`.

- **Empty.** Type `-history`. An orange embed reads "No songs have been played yet."
- **Refusals.** Type `-history --limit 0`, then `-history --limit 51`. Each gets a red
  "--limit must be between 1 and 50". Type `-h --limit abc`. A red embed reads "Invalid
  flags: Could not convert to 'int' for flag 'limit'". `$V state <guild>`: history still
  `(none)`.
- **Live is not history.** Type `-play https://youtu.be/dQw4w9WgXcQ` and wait for its Now
  Playing card. Type `-h`. Under the Now Playing block: "No songs have been played yet."
- **Skipped counts.** Type `-p darude sandstorm`, wait for `👍`, then `-skip` (`⏭`).
  `$V state <guild>`: the `history` list holds one JSON entry with `"title"` set to the
  first song and `"played_secs"` at the position where it was skipped. Type `-h`. After the
  Now Playing block comes one embed "1. <first title>": its link, then "<m:ss> / 3:33 ·
  requested by @<user> · <date time>". `<m:ss>` is `played_secs`.
- **Interrupted records once.** With the second song live, type
  `-p --now --timestamp 3:25 https://youtu.be/dQw4w9WgXcQ`. The command gets `⏯️`, and the
  reply says "<second song> will resume at `<pos>`". About 8s later the inserted song ends
  by itself and the second song resumes. `$V state`: two entries. The newest has
  `"played_secs"` near 213. There is no row for the second song yet.
- **Stopped counts.** Type `-stop` (`👋`). `$V state`: three entries, the second song
  first, with `"played_secs"` at least `<pos>`.
- **Order and compare.** Type `-h`. Three embeds, sorted by when each song started: "1." is
  the inserted song (ended by itself), "2." the second song, "3." the skipped first play.
  The `$V state` list is in end order (second song first), so 1 and 2 are swapped. Each
  `played_secs` and `title` matches its embed.
- **Limit.** Type `-h --limit 1`. Exactly one embed, "1. <same title as above>".
- **Alias and help.** Type `-h --help`. The card reads "-history(1)", with SYNOPSIS,
  DESCRIPTION, EXAMPLES and NOTES fields.
- **Survives restart.** `$V restart --crash`, wait for READY, then type `-h`. The same three
  embeds, in the same order.
- **Proof.** One screenshot with the refusals and the 3-embed `-h` reply. `$V snap
  history-after` holds the matching `history` list.

## Gotchas

- Out of voice, every `-h` gets red "You are not connected to a voice channel, you silly
  baka <name>". Exception: `--limit abc` is parsed first and gets the flag error.
- `-h 5`, `-h --limit` with no number, `-h --limit=5` and `-h —limit 5` silently show the
  default 10.
- YouTube links carry `?v=`. Strip query strings in the reader or Claude in Chrome blocks
  the value, and compare titles instead.
- In the bot's channel the first `article`s are the Now Playing block. Count only titles
  starting with "<n>. ".
- `-jump` records only the live song it skips. Queued songs it drops never played and are
  not recorded.
