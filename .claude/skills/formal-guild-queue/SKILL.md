---
name: formal-guild-queue
description: "Check that songs are not lost, repeated or stuck, and that -remove takes out what it names, when commands, Redis replies, failed lookups and song ends land in any order. Runs the real GuildQueue and MusicPlayer code through every order in about two minutes. Use before and after changing src/guild_queue.py, the playback loop, prefetch, interject or queue_* methods in src/musicplayer.py, the queue writes in src/redis_client.py, or when a queue bug looks like a race."
---

# Check the queue and playback code

The queue lives twice: in memory, and in Redis so a restart can bring it back. The
playback loop, the prefetch of the next song, and every user command change both copies
while waiting on each other. This check runs that real code and tries every order in
which the outside world can act on it.

```bash
# from the checkout you are changing
.claude/skills/formal-guild-queue/run.sh

# from a worktree that has no .claude/skills of its own
"$(git rev-parse --git-common-dir)/../.claude/skills/formal-guild-queue/run.sh"
```

It checks the checkout you stand in, and its first line says which. It needs the project's
Python environment (`just install`; a worktree borrows the main checkout's) and nothing
else: no Docker, Redis or Discord. It takes about two minutes on an 18-core Mac.

| Option | Use |
|---|---|
| `--full` | also every set of three commands, and failures during every pair: about 10 minutes. Run it before merging a change to the loop, the prefetch or `GuildQueue` |
| `--only=TEXT` | only scenarios whose name contains TEXT, such as `--only=-clear` |
| `--known` | also print the story of each open finding |

## What it promises

| Promise | If it breaks |
|---|---|
| Every queued song plays exactly once, unless it was removed or failed to load | users lose a song, or hear one twice or after clearing it |
| The bot never sits idle with a song in its queue | playback stops until someone notices |
| The queue saved in Redis is the queue in memory, or is flagged for a rewrite | after a restart the bot plays the wrong songs |
| The queue and player code raises nothing unexpected, and never freezes | the whole bot stops, in every server |
| `-remove` takes out every song it names, except one that is starting to play | the bot says a song "is starting now" while another still plays, and plays the song the user removed |

The last promise is `queue_remove_positions`' docstring ("#1 held by the prefetch is settled
first, so the next song is removable") and `GuildQueue.remove`'s ("an in-flight dequeue is
never removed"). A song is starting when no other song is playing: only then does the loop,
not the prefetch, hold it.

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
Redis is out of date and will rewrite it. `Redis LPOP: refused` never ran; `reply lost`
ran, but the bot was told it failed.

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
one is finding 5.

**Finding 4: `-remove` keeps a song as starting because the queue changed while it waited.**
Found 2026-12-28 at e4d3a0af. `MusicPlayer._remove_from_queue` decides whether to settle the
prefetch before `GuildQueue.remove` or `remove_positions` waits for the queue's mutex, and
never decides again. During the wait a prefetch can claim the head (after the Now Playing
card, after `-shuffle`, after a `-play`), or a `-play` can make a position real that was past
the end, which skips the settle on purpose. Holding the mutex, the removal then refuses #1 as
starting while another song plays: the reply says it "is starting now", and it plays.
Shortest: two `-remove --pos 1` while a song starts; `-remove B` behind `-remove --pos 2`, and
`-remove --pos 1 2` on a one-song queue behind `-play --next`, do it too. Trigger:
`REMOVAL_WAITED` in `world.py`, set when the removal that refused had to wait for the mutex.
A fix has to settle against the queue the removal holds, not the one it saw before waiting.

## What it covers

Last confirmed to describe the code at commit **e4d3a0af**.

| File | Covered |
|---|---|
| `src/guild_queue.py` | `GuildQueue`, except `restore_crashed` and `restore_entries` |
| `src/musicplayer.py` | `loop`, `_prefetch_next_song`, `ensure_prefetch`, `settle_prefetch`, `_cancel_prefetch`, `_neutralize_prefetch`, `_restart_prefetch`, `_retire_failed_dequeue`, `interject`, `still_live`, `stop_if_live`, `removal_tier`, `_remove_from_queue`, and `queue_put`, `queue_put_next`, `queue_get`, `queue_clear`, `queue_shuffle`, `queue_remove`, `queue_remove_positions` |
| `src/redis_client.py` | `_guild_op`, and the `GuildRedisStore` methods that write the queue |
| `src/util.py` | `cancel_task` |
| `src/play_pipeline.py` | copied by hand into `COMMANDS` in `check.py`: the order in which `enqueue_single`, `enqueue_playlist` and `interject_flow` settle the prefetch, take the place lock and insert |
| `src/commands/remove.py` | copied by hand into `COMMANDS`: `-remove <link>` scores its tier under the place lock (`PlayRegistry.between_puts`) and removes after releasing it; `--pos` removes without the lock |

To see whether it needs another look:

```bash
git log --oneline e4d3a0af..HEAD -- src/guild_queue.py src/musicplayer.py src/redis_client.py src/util.py src/play_pipeline.py src/commands/remove.py
```

The check runs the real code, so most changes need no edit here. Read those commits for a
new wait, a new Redis command, or a changed order in `play_pipeline.py` or `commands/remove.py`. Move the commit
above forward only after you have done that and the check describes the new code. If it has
fallen far behind, use `/maintain-formal-verification-skill`.

**Bounds.** One server. Queues of 1 to 5 songs. One or two commands at a time, three with
`--full`, plus `-play playlist`, `-play new`, `-clear`, `-shuffle` together, the four that
left the bot idle before finding 3 was fixed. At most one failed lookup and one failed Redis command
per run. In the default run the two do not happen together when there are two commands.

**Assumed.** Events land while the bot is waiting. The scenarios marked `events may
overlap` also land a second event up to 12 scheduler passes into its reaction. `-shuffle`
always reverses. No timeout fires.

**Not covered.** `-replay`, `-skip` beyond a song ending, `-stop`, `-resume` and the idle
disconnect; `-play` into an empty voice channel (`queue_put_front`); stream retries; the
place-lock and song-start timeouts; `-remove` matching a request that is still being
placed, which it scores outside the queue; reading the queue back after a restart; the history
outbox; a real Redis, Discord, yt-dlp or ffmpeg. A search stops at the first break on each
path, so it says nothing about what follows one.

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
  (`--only=--pos` finds it in about 25 seconds)
- `queue_remove_positions`: change `settle=removable` to `settle=False` (`--only=--pos`
  finds it in about 25 seconds)
- `queue_remove`: change `settle=self._claimed_head_matches(needle, tier)` to `settle=False`
  (`"--only=-remove B"` finds it in about 10 seconds)

Two breaks it does not catch. Deleting `self._generation += 1` from `GuildQueue.clear`: in
these scenarios the cursor reset beside it already refuses the cleared song. Deleting
`self._sync_wake()` from `GuildQueue.get_nowait`: in these scenarios another
`_sync_wake()` runs before the loop's next `get()`, so the stale set never spins it.
