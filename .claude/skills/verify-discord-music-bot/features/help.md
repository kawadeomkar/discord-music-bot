# Help

`-help` replies with one man-page-style embed, "MUSICBOT(1)": a SYNOPSIS, every command
grouped under PLAYBACK, QUEUE and UTILITY COMMANDS with its aliases and a one-line summary,
then SOURCES and NOTES. `-help <command>` (or any alias of it) replies with that command's
own page, "-<name>(1)", holding SYNOPSIS, DESCRIPTION, EXAMPLES and NOTES. Adding `--help`
to any command does the same. An unknown name gets a red "No command called" embed. Help
needs no voice channel and adds no reactions.

## Sub-features

- `help-overview`: `-help` (alias `-commands`) posts the full command list in one embed. No
  pages, buttons or menus.
- `help-categories`: three sections in a fixed order. `-jump` is the last QUEUE entry. No
  "OTHER COMMANDS" section exists.
- `help-command`: `-help <name>` posts that command's man page.
- `help-alias`: `-help <alias>` resolves to the command (`-help np` gives "-now(1)").
- `help-flag`: `<command> --help` gives that command's page, without voice and without
  running the command.
- `help-unknown`: an unknown name, a category name, wrong case or extra words get a red
  error embed.
- `help-not-h`: `-h` is `-history`, not help.

## How to get to it (user POV)

- Type `-help` or `-commands`.
- Type `-help <command or alias>`, e.g. `-help jump` or `-help np`.
- Add `--help` to any command, e.g. `-play --help`.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. Voice is not needed.
- The bot is idle. With a song live in this channel, each reply comes under the Now Playing
  block.
- `$V snap help-before`.

- **Overview.** Type `-help`. One bot message with one embed titled "MUSICBOT(1)". Its
  description reads "musicbot — plays YouTube, Spotify and SoundCloud audio in your voice
  channel". The fields come in this order: "SYNOPSIS", "PLAYBACK COMMANDS", "QUEUE
  COMMANDS", "UTILITY COMMANDS", "SOURCES", "NOTES". The footer reads "24 commands · -help
  <command> for details". There is no "OTHER COMMANDS" and no "(cont.)" field, and no
  reaction on the command.
- **Placement.** In the same embed, PLAYBACK lists play, playnow, playnext, pause, resume,
  skip, replay, restart, stop, volume. QUEUE lists queue, now, history, leaderboard,
  analytics, shuffle, remove, clear, jump; its last entry is "-jump, -j <position>" over
  "skip ahead to a queue position". UTILITY lists help, join, settings, ping, debug; it
  starts with "-help, -commands [command]". `-h` appears only in "-history, -h [--limit N]".
- **Alias of help.** Type `-commands`. A second "MUSICBOT(1)" embed with the same footer.
- **Command page.** Type `-help jump`. The embed is titled "-jump(1)" and its description
  reads "jump — skip ahead to a queue position". SYNOPSIS: "-jump <position>" and "-j
  <position>". DESCRIPTION starts "Skips straight to the song at that position in -queue".
  EXAMPLES: "-jump 3" and "-j 3". NOTES starts "A position is the song's number in the
  queue". Footer: "Queue · -help for the full command list".
- **By alias.** Type `-help np`. The embed is titled "-now(1)", with SYNOPSIS lines "-now",
  "-np", "-rn", "-nowplaying". There is no NOTES field.
- **`-h` is history.** Type `-h --help`. The embed is titled "-history(1)", with SYNOPSIS
  "-history [--limit N]" and "-h [--limit N]".
- **Flag without voice.** Type `-play --help`. The embed is titled "-play(1)", with
  SYNOPSIS "-play [--now|--next] <url|search>", "-p [--now|--next] <url|search>", "-sing
  [--now|--next] <url|search>". The bot does not join voice and no `👍` appears.
- **Cog name.** Type `-help MusicBot`. Another "MUSICBOT(1)" embed.
- **Unknown.** Type `-help bogus`. A red embed with no title reads "No command called
  "bogus"." then "Run -help to see every command."
- **Category and case.** Type `-help Playback`. The red embed reads "No command called
  "Playback".". Type `-help PLAY`: it reads "No command called "PLAY".".
- **Extra word.** Type `-help play now`. The red embed reads "Command "play" has no
  subcommands." then "Run -help to see every command."
- **Proof.** One screenshot showing `-help` and its full embed, and one showing the error
  replies. `$V snap help-after`: the guild's Redis keys match `help-before`.

## Gotchas

- Everything is typed. Help has no buttons, menus or pages: the whole list fits in one
  embed.
- Names are case-sensitive. `-HELP` or `-Help` gets no reply at all (unknown commands are
  dropped silently), and `-help Play` is "not found".
- Leave the prefix off the argument: `-help -play` gets "No command called "-play".".
- `--help` anywhere in a message diverts to that command's page, even inside a search
  phrase. `-help play --help` shows "-help(1)", not "-play(1)".
- A markdown bullet "- help" runs help, because a space after the prefix is allowed.
- With debug mode on for the server, each footer gains a debug line. Assert with "starts
  with".
- NOTES always says "**0:10**" for the leave-when-alone disconnect, whatever this server
  has set.
