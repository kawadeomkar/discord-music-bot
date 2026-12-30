# discord-music-bot verification map

The maintained source for proving the bot's user-facing behavior. Read this index, then
use the matching feature file as the recipe. Launch, doctor, evidence and cleanup are in
`../SKILL.md`; `$V` is `.claude/skills/verify-discord-music-bot/scripts/vmb`.

## Baseline preconditions

- `$V up` printed READY and `$V doctor` prints HEALTHY.
- A NEW Chrome tab is open at `https://discord.com/channels/<VERIFY_GUILD_ID>/<VERIFY_TEXT_CHANNEL_ID>`, logged in as the user.
- The user's account is listed under the voice channel row
  `[data-list-item-id="channels___<VERIFY_VOICE_CHANNEL_ID>"]` (voice features only).
- The bot is idle: `$V state <VERIFY_GUILD_ID>` shows no `now_playing` hash and an empty queue.
  If not, type `-clear` then `-stop`.

## Driving conventions

- Every action is a command typed into the `Message #…` textbox and sent with Enter.
  Commands are literal; keep flags and spacing as written.
- Read replies with the DOM reader in `../SKILL.md` "Drive". Poll for the reply; never
  assert on a fixed sleep.
- Acknowledgements come two ways: an embed reply, or an emoji reaction the bot adds to
  the user's own message (`⏸️` pause, `⏭` skip and resume, `👋` stop/join, `👍` queued,
  `⏯️` `--now` and `-replay`, `🔁` restart, `🔀` shuffle, `🗑️` clear).
  Read reactions from the message's `li` (elements whose `aria-label` mentions the
  reaction).
- `$V snap <feature>-before` before the first action and `$V snap <feature>-after` after
  the last.

## Proof and skip reporting

- Proof = the typed command and the reply in one screenshot, plus a `snap` showing the
  matching Redis state and processes.
- Playback proof additionally needs `## ffmpeg children:` above 0 in the snap and the bot
  listed under the voice channel row.
- Report an unreachable path with the command typed and the unmet precondition
  (e.g. "user not in voice"). Never report it verified through a different path.

## Feature entry contract

Each feature file starts with an H1 and one paragraph of user-visible behavior, then
exactly four H2s in order: `Sub-features`, `How to get to it (user POV)`,
`Driving it with Claude in Chrome + vmb` (starting with `Preconditions:`), `Gotchas`.

## Features

- [Health check](./ping.md): `-ping`, the live health dashboard. Needs no voice; the cheapest proof the instance answers.
- [Play a song](./play.md): `-play` by search and by link: joining voice, the Now Playing card, and queueing behind a playing song.
- [Pause and resume](./pause-resume.md): `-pause` and `-resume`, plus their already-paused and nothing-paused replies.
- [Queue view](./queue.md): `-queue` listing what waits to play.
- [Skip and stop](./skip-stop.md): `-skip` advancing the queue, `-stop` leaving voice.
- [Replay](./replay.md): `-replay`, the last finished song again, interrupting a live one.
- [Restart](./restart.md): `-restart`, the live song again from `0:00`.
- [Remove](./remove.md): `-remove` by link, by another spelling, by collection and by `--pos`.

## Driven live

Steps whose expected replies were observed on Discord, not only read from the code. Move a
step here once a run drives it; correct the recipe first if Discord showed otherwise.

| Run | Commit | Steps |
|---|---|---|
| 2026-12-27 | f3948ba6 | `ping.md`: all. `play.md`: cold start, playback is real, queue behind. `skip-stop.md`: stop |
| 2026-12-28 | aa8162ee | `play.md`: cold start, queue behind. `skip-stop.md`: skip, stop. No recipe yet, so replies were read live: `-replay`, `-restart`, `-shuffle`, `-remove` (spellings, `--pos`, a collection) |
| 2026-12-29 | 88ed0e92 | `play.md`, `pause-resume.md`, `queue.md`, `replay.md`, `restart.md`, `remove.md`: all |
| 2026-12-28 | e71166df | `play.md`: cold start, queue behind. `skip-stop.md`: stop. Read live: `-remove` by a SoundCloud short link (typed, and resolved inside `-remove`), by an `m.soundcloud.com` link, `--pos #3, #5`, the playlist link its reply offers, and during a 132-track playlist load; `-queue`, `-clear` |
| 2026-12-30 | 3bc35cbc | `play.md`: cold start (`--timestamp 2:00`), queue behind. `queue.md`: list, ETA, playing and paused. `skip-stop.md`: skip paused, stop |
