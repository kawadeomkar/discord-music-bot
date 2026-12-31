# Join voice

`-join` (alias `-summon`) connects the bot to the voice channel the user is in, deafened,
and answers with `👋` and a one-line latency embed. If the bot is already there it answers
the same way. If it sits alone in another channel it moves to the user's. A user outside
voice gets a red refusal. Left alone, the bot counts down on a live card and leaves; left
idle with nothing queued, it leaves after 5:00 with no card.

## Sub-features

- `join-idle` connects from idle: `👋` and a "Ping - latency in ms" embed.
- `join-already-here` repeats both replies with no separate reply; the bot stays put.
- `join-move` moves the bot from a channel it is alone in and ends the alone card on
  "Someone rejoined".
- `join-alone-countdown` shows the "No users remaining in voice channel" card, then leaves.
- `join-refuse-no-voice` refuses with a red embed when the user is not in voice.

## How to get to it (user POV)

- Type `-join` or `-summon`. Both take no arguments.
- `-play`, `-replay` and `-resume` run the same join on a cold start.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, including the user listed under the voice channel row.
- `$V state <guild>` shows no `voice_channel_id`, no `now_playing` and an empty `queue`. A
  kept queue starts playing on `-join`. If not, type `-clear` then `-stop`.
- `$V snap join-before`.
- Move step only: a second voice channel where the dev bot has View Channel, Connect and
  Speak.

- **Join from idle.** Type `-join`. Within ~5s the bot appears under the voice channel
  row, marked Deafened. The command gets `👋`. The bot posts an embed titled "Ping -
  latency in ms" that reads "Ping: **<n>** milliseconds!". No Now Playing card.
  `$V state <guild>` shows `guild:<id>:state` with `voice_channel_id` =
  `VERIFY_VOICE_CHANNEL_ID` and `text_channel_id` = `VERIFY_TEXT_CHANNEL_ID`.
  `$V snap join-joined` reads `## ffmpeg children: 0`.
- **Already here.** Type `-summon`. The bot gives the same `👋` and posts another "Ping -
  latency in ms" embed. There is no "already connected" reply. The bot stays in the same row
  and the state hash is unchanged.
- **Move (optional; needs a second voice channel, which the test guild does not have at
  07b223ad).** Ask the user to move to the second voice channel. The bot posts an
  orange card "No users remaining in voice channel": "All users have disconnected. The bot
  will disconnect in **10 seconds** unless someone rejoins." Type `-join` at once. You get
  `👋` and the latency embed. The bot appears under the second channel, and the card's final
  frame reads "Someone rejoined" / "The disconnect countdown was cancelled — playback
  continues." `voice_channel_id` is now the second channel's id. If the card already reads
  "Disconnected from voice channel", the join was a fresh connect: report the move
  unverified.
- **Alone countdown.** Ask the user to leave voice. The orange card above appears and counts
  down each second. After ~10s it reads "Disconnected from voice channel": "The bot has left
  the voice channel. Its queue is kept for 24 hours — `-resume` picks it back up." The bot
  leaves the voice row. `$V logs` shows "Bot still alone in guild <id> after 10s —
  disconnecting". A reply that hosted the Now Playing block keeps only its own embed.
  `$V state <guild>` has no `voice_channel_id`, `text_channel_id` or `current_song`: as
  after `-stop`, the song that was playing goes to `history`, and only the queue is kept.
- **Refusal.** With the user still out of voice, type `-join`. A red embed with no title
  reads "You are not connected to a voice channel, you silly baka <username>". There is no
  `👋`, nothing joins, and no `voice_channel_id` is written.
- **Proof.** Screenshot of the channel with each command, its `👋` and embed, the
  countdown card's final frame, and the voice row. Keep `snap-…-join-joined` and
  `$V snap join-after`.

## Gotchas

- With nothing queued, a joined bot leaves after `leave-when-idle` (default 5:00) and posts
  no card. Only the log line "Queue timed out, disconnecting" shows it. If you skip the
  alone step, type `-stop` (`👋`) before the next recipe.
- `-join` opens the playback gate, so a queue kept by an earlier `-stop` or alone
  disconnect restores and starts playing. Run `-clear` first.
- The alone countdown is 10s by default (10–120s, `-settings leave-when-alone`). The move
  step has to land inside it.
- "Bot is already being used in channel <name>" needs another human in the bot's channel.
  You cannot reach it with one account, so report it unverified.
- At this commit nothing checks the bot's voice permissions before connecting. A channel
  the bot cannot Connect to probably fails after ~10s with a red "Command failed"
  `**TimeoutError:** ` embed. Do not change channel permissions to test this.
- "Couldn't finish connecting to your voice channel. Run `-join` again to retry with a
  fresh connection." appears only after a half-finished handshake. Do what it says.
- While a song plays, the latency embed carries the Now Playing block above it.
