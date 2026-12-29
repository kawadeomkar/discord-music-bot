# Health check

`-ping` replies with a live-editing health dashboard: it probes Discord, Redis, Spotify,
Postgres and OTel and reports the bot, yt-dlp and ffmpeg versions, updating itself
for a few seconds. It needs no voice channel, so it is the first thing to drive after
launch.

## Sub-features

- `ping-reply` posts the dashboard embed in the channel the command was typed in.
- `ping-live` edits that same embed in place until its deadline.
- `ping-aliases` answers to `-latency`, `-l`, `-delay`, `-health` and `-status`.

## How to get to it (user POV)

- Type `-ping` in any channel the bot can read.
- Type one of the aliases listed above.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. Voice is not needed.

- **Send.** Type `-ping` and press Enter. Within ~5s the newest bot message carries an embed.
- **Read.** Run the DOM reader. The embed is titled "🏓 Pong — service health" (the reader
  sees " Pong — service health": the emoji is an image) and has a Latency and a Versions
  field. In a verify run Postgres reads "off (archive disabled)", OTel "off" and the
  footer "environment: verify". None of these is a failure.
- **Live edit.** The message posts at once and fills in as each probe answers, usually
  within a second. Run the reader again 2s later: the same message id holds the results,
  no second message was posted, and the message carries Discord's "(edited)" marker.
- **Alias.** Type `-health`. A second dashboard embed appears.
- **Proof.** Screenshot showing both commands and both embeds; `$V snap ping-after`
  (Redis holds `health:ping` for 30s after a probe: `$V redis TTL health:ping` > 0).

## Gotchas

- `-ping` has `max_concurrency(1, guild)`: a second `-ping` sent while the first is
  still live-editing gets "A `ping` request is already running in this server." Wait for
  the first to stop changing before testing an alias.
- A Redis row that reads as down means the bot is not using the private Redis. Run
  `$V doctor` before trusting anything else in the run.
