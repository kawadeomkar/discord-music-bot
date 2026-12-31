---
name: formal-guild-queue
description: "Check that songs are not lost, repeated or stuck, that -remove takes out what it names, and that a restart after the bot process is killed brings the queue back, when commands, Redis replies, failed lookups, song ends and the process dying land in any order. Runs the real GuildQueue and MusicPlayer code, restore included, through every order in about three to four minutes. Use before and after changing src/guild_queue.py, the playback loop, prefetch, interject, queue_* methods or _restore_state in src/musicplayer.py, the parked-song reading in src/guild_state.py, the queue and parked-song writes in src/redis_client.py, or when a queue bug looks like a race."
---

# Check the queue and playback code

The queue lives twice: in memory, and in Redis so a restart can bring it back. The
playback loop, the prefetch of the next song, and every user command change both copies
while waiting on each other. This check runs that real code and tries every order in
which the outside world can act on it, including the process being killed and a new one
restoring the queue from Redis.

```bash
# from the checkout you are changing
.claude/skills/formal-guild-queue/run.sh

# from a worktree that has no .claude/skills of its own
"$(git rev-parse --git-common-dir)/../.claude/skills/formal-guild-queue/run.sh"
```

It checks the checkout you stand in, and its first line says which. It needs the project's
Python environment (`just install`; a worktree borrows the main checkout's) and nothing
else: no Docker, Redis or Discord. It takes about three to four minutes on an 18-core Mac.

| Option | Use |
|---|---|
| `--full` | also every set of three commands, failures during every pair, a restart beside two commands or a failed Redis command, and two restarts: about 16 minutes. Run it before merging a change to the loop, the prefetch, the restore or `GuildQueue` |
| `--only=TEXT` | only scenarios whose name contains TEXT, such as `--only=-clear` |
| `--known` | also print the story of each open finding |

## What it promises

| Promise | If it breaks |
|---|---|
| Every queued song plays exactly once, unless it was removed or failed to load | users lose a song, or hear one twice or after clearing it |
| The bot never sits idle with a song in its queue | playback stops until someone notices |
| The queue saved in Redis is the queue in memory, or is flagged for a rewrite | after a restart the bot plays the wrong songs |
| The queue and player code raises nothing unexpected, and never freezes | the whole bot stops, in every server |
| `-remove` takes out every song it names, except one that is starting to play | the bot says a song "is starting now" while another still plays, and plays the song the user asked to remove |
| A restart queues what Redis saved, in order, the parked song first | after a deploy the bot plays the wrong songs, or in the wrong order |
| Across a restart every queued song still plays once, and the song the crash cut off plays its rest once | a deploy loses a song, or plays one twice |

The `-remove` promise is `queue_remove_positions`' docstring ("#1 held by the prefetch is settled
first, so the next song is removable") and `GuildQueue.remove`'s ("an in-flight dequeue is
never removed"). A song is starting when no other song is playing: only then does the loop,
not the prefetch, hold it.

The restart promises are the code's own. CLAUDE.md: "Playback survives restarts: the bot
rejoins voice and resumes the interrupted song where it left off". ARCHITECTURE.md,
Deployment: "the pod is killed without cleanup and the next boot's crash recovery resumes
playback". `_restore_state`: "After the crashed head, so the interrupted song plays first".
`restore_entries`: "Re-queue persisted entries after a restart, in order"; `restore_crashed`
puts the parked song "at the front". `pop_queue_and_start_song`: a crash observes the song
"either still queued or dequeued with every now-playing field set, never absent from both".
ARCHITECTURE.md, "At-most-once delivery for crash recovery": the parked song is "deleted
when it stops"; "one present at startup means a mid-song crash". ARCHITECTURE.md,
`-play --now`: "a crash mid-interjection recovers the parked song from the queue like any
other".

Three outcomes are accepted. A song a restart re-queued from the parked slot is in memory
only until it starts, so a second death before then loses it ("At-most-once delivery for
crash recovery"). While the mirror is flagged, a restart brings back what Redis holds, a
lost or repeated song included ("Errors degrade persistence, never playback": "Redis being
down means no crash recovery"; Queue Operations: a crash after a start transaction that did
not land replays the song, "a duplicate, never a loss"). A command still running when the
process dies had not replied, so it promised nothing: a song it was adding is owed only if
Redis kept it, and one it was taking out stays out if Redis lost it. That last rule is the
check's, not a doc's.

## Reading the result

`PASSED: nothing new` (exit 0) means no break except the open findings below.

`NEW BREAK` (exit 1) prints the shortest sequence found, one outside event per line, with
the queue after each:

```
  0. start                              memory [(A) B C]       Redis [A B C]
  1. user runs -play --next next        memory [(A) next B C]  Redis [A B C]
  2. Redis LPUSH: ok                    memory [(A) next B C]  Redis [next A B C]
```

`(A)` is claimed: the loop or the prefetch is working on it. `flagged` means the bot knows
Redis is out of date and will rewrite it. `parked A` is the song the state hash records as
playing, which a restart queues first. `Redis LPOP: refused` never ran; `reply lost` ran,
but the bot was told it failed. After `the bot process dies`, memory is the new process's,
with its restore done.

**A bug in the code, or a gap in the check?** Walk the sequence through the code, event by
event.

- Every step can happen: it is a bug. Run the check on an unchanged checkout to see
  whether your change caused it. Report it or fix it. Do not edit the check to pass.
- `HARNESS BUG`, a traceback, or a break that says `AttributeError`, `TypeError` or
  `world.py does not know Redis ...`: usually the code now uses something `world.py` does
  not stand in for. Add it there, then rerun.
- `finding N: GONE`: the code no longer does it. If you fixed it, follow "Fixed a finding".

## Open findings

A finding left open is a bug the check expects: it passes while the bug is there, and a
different break that needs the same trigger first is filed under the same finding, so reread
`--known` output after changing nearby code. A fixed finding's number is not reused; the next
one is finding 7.

**Finding 5: a restart plays again a song that stopped before the loop waited on it.**
Found 2026-12-28 at e4d3a0af, narrowed in 2.63.8. The start transaction parks the song in
the state hash, and `_restore_state` re-queues whatever is parked. Once the loop is in
`play_next.wait()`, the song's end deletes the park before the loop's next wait outside the
process, and `interject` deletes it in the MULTI that pushes the resume tail. But
`vc.play()` comes before the start transaction, and the loop awaits that transaction and
the Now Playing post before it reaches `play_next.wait()`: a song that stops in between
(a `-skip` while its card posts) stays parked until the loop gets there. It takes no
command: the restored A starts, A ends while its card posts, the process dies, and A plays
again. Trigger: `STALE_PARK` in `world.py`, set when the process dies while Redis parks a
song that is not playing and not owed its rest, and the loop had not reached
`play_next.wait()` for the last song it started (`World.waited`). The same stale park after
the loop waited is a new break. A fix has to send the delete when the song stops, from the
`after` callback, landing after this song's start transaction and before the next one's.

**Finding 6: a restart plays again a song a command stopped, if the process dies before
its end runs.** Found 2026-12-30 while adding `-jump`. `vc.stop()` leaves the park in place;
it goes when the player thread calls `after` and the loop, woken, deletes it. A process
death in between (one audio frame and a loop pass) re-queues the stopped song. `-skip` stops
a song the same way and is not modelled, so only `-jump` reaches it here; `interject` does
not, because its MULTI deletes the park before it stops the song. Trigger: `STOPPED_PARK`
in `world.py`, set when the process dies while Redis parks the song `Voice.stop()` stopped
and its end has not run. A fix deletes the park before the stop, as `interject` does.

## What it covers

Last confirmed to describe the code at commit **b66d1ff1**.

| File | Covered |
|---|---|
| `src/guild_queue.py` | `GuildQueue` |
| `src/musicplayer.py` | `start`, `_restore_state`, `loop`, `_prefetch_next_song`, `ensure_prefetch`, `settle_prefetch`, `_cancel_prefetch`, `_neutralize_prefetch`, `_restart_prefetch`, `_retire_failed_dequeue`, `interject`, `still_live`, `stop_if_live`, `removal_tier`, `_remove_from_queue`, and `queue_put`, `queue_put_next`, `queue_get`, `queue_clear`, `queue_shuffle`, `queue_remove`, `queue_remove_positions` |
| `src/redis_client.py` | `_guild_op`, the `GuildRedisStore` methods that write the queue or park the playing song, `clear_song_end_state` and `get_playback_snapshot` |
| `src/guild_state.py` | reading the parked song back: `GuildStateData.from_redis`, `crashed_position_at`, `SongQueueEntry.from_crashed_state` |
| `src/util.py` | `cancel_task` |
| `src/play_pipeline.py` | copied by hand into `COMMANDS` in `check.py`: the order in which `enqueue_single`, `enqueue_playlist` and `interject_flow` settle the prefetch, take the place lock and insert |
| `src/commands/remove.py` | copied by hand into `COMMANDS`: `-remove <link>` scores its tier under the place lock (`PlayRegistry.between_puts`) and removes after releasing it; `--pos` removes without the lock |
| `src/commands/jump.py` | copied by hand into `COMMANDS`: removes `1..N-1` with `through=N`, without the place lock, then `stop_if_live` on the song read before the removal unless #1 was starting |

To see whether it needs another look:

```bash
git log --oneline b66d1ff1..HEAD -- src/guild_queue.py src/musicplayer.py src/redis_client.py src/guild_state.py src/util.py src/play_pipeline.py src/commands/remove.py src/commands/jump.py
```

The check runs the real code, so most changes need no edit here. Read those commits for a
new wait, a new Redis command, or a changed order in `play_pipeline.py`, `commands/remove.py` or `commands/jump.py`. Move the commit
above forward only after you have done that and the check describes the new code. If it has
fallen far behind, use `/maintain-formal-verification-skill`.

**Bounds.** One server. Queues of 1 to 5 songs. One or two commands at a time, three with
`--full`, plus `-play playlist`, `-play new`, `-clear`, `-shuffle` together, the four that
left the bot idle before finding 3 was fixed. At most one failed lookup and one failed Redis command
per run. In the default run the two do not happen together when there are two commands.
The process dies at most once per run, at any point where the bot waits on the outside
world. In the default run that is with no command or one, and not beside a failed Redis
command; `--full` adds two commands, a failed Redis command, and a second death.

**Assumed.** Events land while the bot is waiting. The scenarios marked `events may
overlap` also land a second event up to 12 scheduler passes into its reaction. `-shuffle`
always reverses. No timeout fires. When the process dies, a queue write it sent applied if
the bot was waiting for its reply, and did not if it was waiting to send it. Any other Redis
command lands at once and never fails, so the start transaction parks the song in the step
its LPOP lands, and the restore finishes before anything else happens. The new process is in
voice already, as `restore_guild` connects before `start()`. The song the crash cut off owes
its rest as one play; the position it resumes from is not checked.

**Not covered.** `-replay`, `-skip` beyond a song ending, `-stop`, `-resume` and the idle
disconnect; `-play` into an empty voice channel (`queue_put_front`); stream retries; the
place-lock and song-start timeouts; `-remove` matching a request that is still being
placed, which it scores outside the queue; a restore whose read fails; `restore_guild`'s gate
and lock; the history, settings and Now Playing card a restart reads; a requester who has left
the server; the history outbox; a real Redis, Discord, yt-dlp or ffmpeg. A search stops at
the first break on each path, so it says nothing about what follows one.

## Changing the check

`world.py` runs the bot and stands in for everything outside it. `check.py` holds the
commands, scenarios, promises and the search.

- **New wait on something outside** (network, thread, process): stand in for it in
  `world.py` and let the search decide when it ends, with `world.outside(name, outcomes)`.
- **New command on the queue:** add it to `COMMANDS`.
- **Changed promise:** edit `broken()`, and name the docstring, test or changelog line that
  says the change is intended.
- **Fixed a finding:** delete its line in `KNOWN`, its trigger in `world.py`, and its
  paragraph above.
- **Leaving a new finding open:** name its trigger in `world.py`, add that name to
  `world.triggers` where the trigger happens, add it to `KNOWN` with the fewest commands it
  takes, and describe it above.

Then check that it can still fail. In a scratch worktree, make one of these breaks, see a
`NEW BREAK`, and undo it:

- `GuildQueue.put_front`: change `if self._cursor or self._mirror_dirty:` to
  `if self._mirror_dirty:`
- `_prefetch_next_song`: delete `self.queue.requeue_front(source)`
- `GuildQueue.remove_positions`: change `pos > self._cursor` to `pos >= self._cursor`
  (`--only=--pos` finds it in about 40 seconds)
- `queue_remove_positions`: change `wants_head=wants_head` to `wants_head=lambda: False`
  (`--only=--pos` finds it in about 35 seconds)
- `queue_remove`: change `wants_head=lambda: self._claimed_head_matches(needle, tier)` to
  `wants_head=lambda: False` (`"--only=-remove B"` finds it in about 15 seconds)
- `_remove_from_queue`: read `wants_head()` once before `await remove(settle)` and have
  `settle` use that answer (`--only=--pos` finds it in about 45 seconds)
- `SongQueueEntry.from_crashed_state`: change `persisted=False` to `persisted=True`
  (`"--only=the bot may die"` finds it in about 20 seconds)
- `GuildQueue.restore_entries`: change `self._items.append(item)` to
  `self._items.appendleft(item)` (`"--only=the bot may die"`, about 10 seconds)
- `_restore_state`: change `parked = guild_state.current_song` to `parked = None`
  (`"--only=the bot may die"`, about 20 seconds)
- `MusicPlayer.loop`: delete the `clear_song_end_state()` after
  `_cancel_heartbeat_task()` (`"--only=the bot may die"`, about 15 seconds)
- `interject`: change `unpark=resume is not None` to `unpark=False`
  (`"--only=the bot may die"`, about 20 seconds)

Only the restart scenarios reach the last five: every other scenario starts with the
restore done, and no process dies.

Two breaks it does not catch. Deleting `self._generation += 1` from `GuildQueue.clear`: in
these scenarios the cursor reset beside it already refuses the cleared song. Deleting
`self._sync_wake()` from `GuildQueue.get_nowait`: in these scenarios another
`_sync_wake()` runs before the loop's next `get()`, so the stale set never spins it.
