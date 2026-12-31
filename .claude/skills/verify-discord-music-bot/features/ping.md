# Health check

`-ping` posts a health dashboard at once and edits that same message as each probe
answers. It probes the Discord gateway, Redis, Spotify, Postgres and the OTel collector,
and lists the bot, yt-dlp, ffmpeg, Python and discord.py versions. Editing stops when the
last probe answers, usually within a second; a probe still out at 3s reads "failed". It
needs no voice channel and no permission, so it is the first thing to drive after launch.

## Sub-features

- `ping-reply` posts the dashboard embed in the channel the command was typed in.
- `ping-live` edits that same message as probes answer; no second message is posted.
- `ping-aliases` answers to `-latency`, `-l`, `-delay`, `-health` and `-status`.
- `ping-help` `-ping --help` shows the command's help page instead of probing.

## How to get to it (user POV)

- Type `-ping` in any channel the bot can read. Any member; voice is not needed.
- Type one of the aliases listed above.
- Add `--help` anywhere in the message for the help page.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`. Voice is not needed.
- A few seconds have passed since `$V up` printed READY.
- `$V snap ping-before`.

- **Send.** Type `-ping` and press Enter. Poll the DOM reader until the newest bot message
  carries exactly one embed.
- **Read.** The title reads "Pong — service health" (the 🏓 is an image). Fields "Latency"
  then "Versions". Latency rows, in order: "Discord gateway" "<n> ms"; "Redis" "<n> ms";
  "Spotify API" "<n> ms" ("n/a (not configured)" without Spotify keys in `.env`);
  "Postgres" "off (archive disabled)"; "OTEL collector" "off". Rows are padded with
  spaces: match words, not spacing. Versions: "Bot" with the pyproject version, "yt-dlp",
  "ffmpeg", "Python … · discord.py …". Footer exactly "environment: verify", with no
  "trace:". The off rows are not failures.
- **Live edit.** Run the reader again 2s later. The same message id holds settled rows, the
  footer no longer ends " · probing…", and no second bot message was posted.
  `$V redis TTL health:ping` prints 1–30.
- **Aliases.** Once the dashboard stops changing, type `-latency`. A new dashboard with the
  same title and fields appears. Repeat, one at a time, for `-l`, `-delay`, `-health` and
  `-status`, waiting for each to settle first.
- **Help.** Type `-ping --help`. The reply is an embed titled "-ping(1)" with the
  description "ping — bot & dependency health + versions" and fields "SYNOPSIS" (`-ping`,
  `-latency`, `-l`, `-delay`, `-health`, `-status`), "DESCRIPTION" and "EXAMPLES". No
  dashboard is posted.
- **Proof.** One screenshot showing `-ping` and its settled embed, plus one alias and its
  embed. `$V snap ping-after`: the `guild:<id>:*` keys match `ping-before`, because `-ping`
  writes only the global `health:ping` (30s TTL). `## ffmpeg children: 0`.

## Gotchas

- `-ping` has `max_concurrency(1, guild)`. A second one sent while the first still probes
  gets an untitled embed "A `ping` request is already running in this server.", which
  names `ping` whatever alias was typed. The window lasts only until the last probe answers
  (under a second, 3s at most), so typed commands rarely hit it.
- "(edited)" appears only if the first send had a pending row. Every row can settle before
  the send, and then the message is never edited. That is not a failure.
- "failed" means the probe was still pending at the 3s deadline; "down (<reason>)" means it
  errored. A Redis "down" carries a Redis code (MISCONF, OOM, READONLY) or an exception
  name: the private Redis is refusing. Run `$V doctor` before trusting anything else.
- "Discord gateway" "down (reconnecting)" means the gateway socket is down. Drive a few
  seconds after READY.
- The dashboard never carries the Now Playing block, even mid-song: it is posted with
  `channel.send`, not the `ctx.send` that attaches Now Playing.
- Under `vmb up --archive` the Postgres row reads "<n> ms", and the bot owner also gets an
  amber "⚠️ Default database password in use" embed if the password is compose's default.
- The first `-ping` in a guild with no player creates one. If nothing joins voice, about
  300s later `$V logs` shows "Playback gate timed out for guild <id> (never connected to
  voice), tearing down player". Ignore it.
