# Replay

`-replay` plays the last song that finished again from `0:00`. With a song live it
interrupts it, and the interrupted song resumes afterwards. With the bot in voice and
nothing live it plays now. With the bot out of voice, `-stop` included, it joins first. A
song parked to resume, or the live one, is passed over, so repeating `-replay` does not
flip between two songs.

## Sub-features

- `replay-live` interrupts the live song: "🔁 Replaying: <title>", with "**<interrupted>**
  will resume at `<pos>`." and `⏯️`.
- `replay-idle` plays the last finished song now when the bot is in voice with nothing
  live: "▶️ Playing now: <title>", "Nothing is playing, so it starts now." and `👍`.
- `replay-cold` joins voice (`👋`, "Ping - latency in ms"), then plays it (`👍`). After a
  `-stop` it replays the song `-stop` cut off, ahead of anything still queued.
- `replay-nothing` refuses with an orange "There's no earlier song to replay." and hands
  back the cooldown.

## How to get to it (user POV)

- Type `-replay` (aliases `-rp`, `-previous`). It takes no arguments. One per server every
  5 seconds; a refusal hands the cooldown back.

## Driving it with Claude in Chrome + vmb

Preconditions:

- Baseline from `README.md`, with the user in voice.
- A fresh `$V up`: the private Redis is not saved, so history starts empty.
- Two different videos ready (A, then B), each with more than a minute to play.
  `$V snap replay-before`.

- **Nothing.** Before any song has finished, type `-replay`. An orange embed reads
  "There's no earlier song to replay." and the command gets no reaction. `$V state` shows
  no `history` list.
- **Set up.** Type `-p <A>`, then `-p <B>`, then `-skip`. B is playing, and A counts as
  finished.
- **Live.** Type `-replay`. The command gets `⏯️`. A card reads "🔁 Replaying: <A>",
  "Requested by: [@<user>]" and "**<B>** will resume at `<pos>`.". The Now Playing card
  switches to A, and its "Up next" names B with "⏮ Resumes at `<pos>`". `$V snap
  replay-live` shows A in `now_playing`, one queue entry for B with `"is_resume":true` and
  `"ts"` at `<pos>`, history's first row naming A, and ffmpeg children above 0.
- **Passed over.** Wait 5 seconds and type `-replay` again. A is live and B is parked, so
  both are passed over. Under the Now Playing block it refuses in orange: "There's no
  earlier song to replay." It never swaps the two. The refusal needs `history` to hold only
  A, as after a fresh `$V up`: with older songs there, the second `-replay` replays the next
  earlier one and parks A.
- **After -stop.** Type `-stop`. It gets `👋` and the bot leaves the voice row. `$V snap
  replay-stop` shows no `now_playing` hash. B's `is_resume` entry is still in `queue`, and
  history's first row is A (the stop recorded it). Type `-replay`. The command gets `👋`
  and `👍`, and the bot rejoins and posts "Ping - latency in ms". An orange "❗ Resumed from
  queue" reads "Playing now: <A> - (<A link>)" and "**1** song from the previous session
  resumes after it.". The Now Playing card shows A from `0:00`, and "Up next" names B with
  "⏮ Resumes at `<pos>`". `$V snap replay-cold`: A in `now_playing`, B still queued,
  ffmpeg children above 0, bot under the voice row.
- **Idle.** Type `-clear`, then `-skip`. The bot stays in voice with nothing live. Wait 5
  seconds after the last `-replay`, then type `-replay`. The command gets `👍`. A blue card
  reads "▶️ Playing now: <A>", "Requested by: [@<user>]" and "Nothing is playing, so it
  starts now.", then the Now Playing card for A. `$V snap replay-idle`: A in
  `now_playing`, empty queue.
- **Proof.** Screenshots of the refusal, the Replaying card with Up next, the cold rejoin
  with "Resumed from queue", and the idle "Playing now" card. Keep the snaps, plus
  `$V snap replay-after`.

## Gotchas

- Out of voice, `-replay` answers before it reads history, with the red "You are not
  connected to a voice channel, you silly baka <name>". It hands the cooldown back.
- A song ended by `-skip` counts as finished. The loop records it a moment later, and
  `-replay` reads that pending play, so a `-replay` straight after a `-skip` still finds it.
- Passing over matches by link, so a finished copy of the live or parked video does not
  count.
- The 5-second cooldown is per server: "`replay` is on cooldown — try again in <n>s."
  (orange). One sent while another still runs gets "A `replay` request is already running
  in this server."
- Only the live route reacts `⏯️`. The idle and cold routes react `👍`.
- A paused live song is told "**<song>** was paused at `<pos>` and will resume from
  there." and comes back playing. With under 5 s left it gets "was nearly finished and will
  not resume.". If its `-restart` copy is next, it gets "was about to restart, so it plays
  again from `0:00` after this."
- A stream that cannot be opened leaves the live song alone. The red card is titled
  "Failed to replay song" with a trace-id footer, and the cooldown is handed back.
- `-stop` keeps the queue (24h TTL), so a parked tail plays again after the cold replay.
  Type `-clear` before `-stop` to get a bare cold replay with no "Resumed from queue" card.
- Right after a restart: orange "Still loading this server's saved queue — try again in a
  moment.", cooldown handed back.
