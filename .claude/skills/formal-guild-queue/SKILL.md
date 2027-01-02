---
name: formal-guild-queue
description: "Check that songs are not lost, repeated or stuck, that -remove takes out what it names, that a session ends cleanly, and that a restart after the bot process is killed brings the queue back, when commands, Redis replies, failed lookups, song ends, voice drops, timeouts and the process dying land in any order. Runs the real GuildQueue, MusicPlayer and session code through every order in about six minutes. Use before and after changing src/guild_queue.py, src/musicplayer.py's loop, prefetch, interject, queue_* methods or _restore_state, src/play_placement.py, src/recovery.py, cleanup() or get_mp() in src/musicbot.py, the -play, -stop, -resume, -replay or -join bodies, the parked-song reading in src/guild_state.py, the queue writes in src/redis_client.py, or when a queue bug looks like a race."
---

# Check the queue and playback code

The queue lives twice: in memory, and in Redis so a restart can bring it back. The
playback loop, the prefetch of the next song, and every user command change both copies
while waiting on each other. This check runs that real code and tries every order in
which the outside world can act on it, including voice dropping, everyone leaving, and the
process being killed and a new one restoring the queue from Redis.

```bash
# from the checkout you are changing
.claude/skills/formal-guild-queue/run.sh

# from a worktree that has no .claude/skills of its own
"$(git rev-parse --git-common-dir)/../.claude/skills/formal-guild-queue/run.sh"
```

It checks the checkout you stand in, and its first line says which. It needs the project's
Python environment (`just install`; a worktree borrows the main checkout's) and nothing
else: no Docker, Redis or Discord. It takes about six minutes with its 8 worker
processes on an 18-core Mac.

| Option | Use |
|---|---|
| `--full` | also every set of three commands, failures during every pair, a restart beside two commands or a failed Redis command, two restarts, and two whole commands beside voice going or a restart: over an hour, or about 35 minutes with `--jobs=18`. Run it before merging a change to the loop, the prefetch, the restore, a teardown or `GuildQueue` |
| `--only=TEXT` | only scenarios whose name contains TEXT, such as `--only=-clear` |
| `--known` | also print the story of each open finding |
| `--jobs=N` | run N worker processes instead of 8 |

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
| Saved songs a restart could not read stay saved | one failed read at startup costs a server its queue |
| A song leaves the queue only by starting, by failing with a message in the channel, or by a command | songs vanish and nobody knows why |
| A song does not come back after a `-clear` | the user clears the queue and hears a song from it |
| A `-play` queues its song or says why not | the user waits for a song that is not coming |
| While a song plays the next one is ready, unless it failed to load | a gap between songs, or a whole lookup's silence |
| When a session ends the bot leaves voice and plays nothing more | `-stop` does not stop it, or a restart brings back a session someone ended |
| When a session ends its queue stays saved | `-resume` has nothing to resume |
| The bot leaves for being alone only while it is alone | it walks out on a listener |
| Alone in voice, the bot is counting down to leave | it plays to an empty channel until its queue ends |
| A server has one player | two queues, each half right, on one voice connection |
| Every ffmpeg process started ends, or belongs to the next song | leaked processes, each holding a connection |
| Each play someone heard has exactly one history row | `-history` and `-leaderboard` miss plays or count them twice |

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

The session promises are the code's too. `cleanup`: "Intentional stop: on_ready must not
recover this guild", "Cancel before disconnecting so the loop cannot start the next song". The
countdown's last card: "Its queue is kept for 24 hours — `-resume` picks it back up".
`claim_current_song_for_history`: "exactly one of the two writes". `_report_dropped`: "Tell the
author why a resolved request did not place". `VoiceWatchdog`: "Disconnects the bot once it is
alone". A song that is playing, or being started or tried again, when a session ends is part of
what the user stopped, so it is not owed. Nor is a message about a song that failed in the same
moment.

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
but the bot was told it failed. `no player` is a server with no session. After `the bot process
dies`, memory is the new process's, once its restore is done. `5 s pass` runs the clock to the
bot's next timer. In a scenario marked `whole commands` a command runs as discord.py would
dispatch it, hooks and checks included, and a restart has to join voice; in the others the
commands drive the player and the new process is in voice already.

**A bug in the code, or a gap in the check?** Walk the sequence through the code, event by
event.

- Every step can happen: it is a bug. Run the check on an unchanged checkout to see
  whether your change caused it. Report it or fix it. Do not edit the check to pass.
- `HARNESS BUG`, a traceback, or a break that says `AttributeError`, `TypeError` or
  `world.py does not know Redis ...`: usually the code now uses something `world.py` does
  not stand in for. Add it there, then rerun.
- `finding N: GONE`: the code no longer does it. If you fixed it, follow "Fixed a finding".

## Open findings

A finding left open is a bug the check expects: it passes while the bug is there, and fails
once it is gone. Each is filed by its cause, which `world.py` marks at the moment it happens,
against the song it happened to, so the same symptom from anything else is a `NEW BREAK`.
Findings 10, 12, 20 and 30 mark the whole session instead: with two sessions or players at
once, a teardown nobody heard, or a stray join, the break can name any song. Finding 14 covers
any next song once the one try at preloading since the last start is spent. Reread `--known`
output after changing nearby code. A fixed finding's number is not reused; the next one is
finding 34.

All but finding 5 were filed 2027-01-01 at 96ad19af (2.66.20). The sequences are the shortest
the check finds, leaving out replies that went well; `--known` prints them in full.

| # | What goes wrong | Sequence | Cause in `world.py` |
|---|---|---|---|
| 5 | A restart plays again a song that was over | A starts, A ends before its record is deleted, the process dies | `STALE_PARK` |
| 7 | A song that fails to preload leaves the queue without a message | A ends, B is preloading, B's lookup fails | `SILENT` |
| 8 | An error in the loop leaves the next song's claim behind: that song is lost, its ffmpeg runs on, and from then on the queue is one song out | A ends, B is ready, the loop raises as it wraps up A | `SHIFTED` |
| 9 | Songs saved before a restart that could not read them are deleted by the next songs queued | the process dies, the restart's read fails, `-play` | `EATEN` |
| 10 | `-stop`, a timeout or a disconnect is ignored while the next song loads, and that song plays | A ends, B is still loading, `-stop`, B's lookup finishes | `DEAF` |
| 11 | A song whose turn comes while voice is down is thrown away, and its ffmpeg runs on | voice drops, A's lookup finishes | `VOICELESS` |
| 12 | A command sent while a restart joins voice makes a second player | the process dies, `-clear`, the bot joins voice | `TWO_PLAYERS` |
| 13 | A song YouTube refused comes back after a `-clear` | A plays, `-clear`, A's stream is refused, the clear lands | `CLEARED_RETRY` |
| 14 | A song added while another plays, or behind one that failed to preload, is not preloaded | A plays alone, `-play new` | `UNREADY` |
| 15 | A preloaded song's ffmpeg outlives the `-clear` or `-stop` that dropped the song | A plays, B is ready, `-stop` | `LEFTOVER` |
| 16 | A song a crash cut off is lost if the session ends before it starts again | a restart brings A back, `-stop` | `UNSAVED_HEAD` |
| 17 | The song that was playing when the loop raised has no history row | A ends, the loop raises | `ERROR_ROW` |
| 18 | A song has two history rows when `-clear` takes it as it loads, and then its lookup fails, a `-play --now` keeps its rest, or the session ends | a restart brings A back, `-clear`, A's lookup fails | `FLUSHED_TWICE` |
| 19 | A song that starts while `-stop` waits for a `-play --now` to finish inserting has no row | A is loading, `-play --now`, `-stop`, A's lookup finishes, the insert lands | `STOP_ROW` |
| 20 | A command sent while a session is still ending, or while one of its commands still waits on Redis, starts another beside it, and the two share a voice connection and a saved queue | A plays, someone disconnects the bot, `-clear` | `OVERLAP` |
| 21 | A `-play --now` cut off by its time limit does not stop the song it interrupted, and that song has no rest queued and no row, or a rest queued that plays twice when another `-play --now` queues a second | A plays, `-play --now`, everyone leaves, Redis stalls past the limit | `CUT_SHORT` |
| 22 | A `-play` that began a session gets no answer if the session ends before its song is found | `-play` from outside voice, the bot joins, someone disconnects it, the search finishes | `UNANSWERED` |
| 23 | A bot killed while it restores does not rejoin when it starts again within a minute | the process dies, and dies again while joining voice | `LOCKED` |
| 24 | A song has two rows when `-stop` lands while the first is being written | A ends, `-stop` as its row is written | `ROW_CUT_OFF` |
| 25 | The rest of an interrupted song fails to preload, a `-clear` lands while the bot takes it off the queue, and the play has no row | `-play --now` over A, the rest of A fails to load, `-clear` | `RETIRE_CUT_OFF` |
| 26 | A song YouTube refused is lost if the process dies before its second try is saved | A's stream is refused, the process dies | `UNSAVED_RETRY` |
| 27 | A `-play --now` that lands as a song starts parks a rest with no start time, so the play's row is dated late | C is starting, `-play --now` | `EARLY_REST` |
| 28 | A song that is open but not yet playing when a session ends keeps its ffmpeg | `-clear` as A loads, A's lookup finishes, `-stop` | `UNSTARTED` |
| 29 | A song whose insert was cut off by its time limit is queued but not preloaded | A plays, `-play --next`, Redis stalls past the limit | `INSERT_CUT_OFF` |
| 30 | A join nobody cancelled outlives the `-stop` or the second joining command sent meanwhile: it puts the bot back in the channel, or times out and takes the working connection down | `-join`, `-play` before the bot has joined, the first join times out | `OUTLIVED` |
| 31 | The rest of an interrupted song has two history rows: a session ends, or the process dies, with its row written and the song still in the saved queue, so it plays again, or is cleared, and gets the other | `-play --now` over A, the new song ends, the rest of A starts, someone disconnects the bot before Redis has the start, `-join` | `EARLY_ROW` |
| 32 | A `-resume` is answered "AssertionError" when its author leaves voice before the bot joins | `-resume`, everyone leaves, the restart reads the saved queue | `AUTHOR_LEFT` |
| 33 | A restart that rejoins a channel everyone has left plays its queue to nobody: only someone leaving starts the countdown | A plays, everyone leaves, the process dies, the bot joins voice | `EMPTY_ROOM` |

**Finding 5 in detail.** Found 2026-12-28 at e4d3a0af, narrowed in 2.63.8. The start
transaction parks the song in the state hash, and `_restore_state` re-queues whatever is
parked. Once the loop is in `play_next.wait()`, the song's end deletes the park before the
loop's next wait outside the process, `interject` deletes it in the MULTI that pushes the
resume tail, and `-skip`, `-jump` and `-restart` delete it before they stop the song
(`unpark_live`). But `vc.play()` comes before the start transaction, and the loop awaits that
transaction and the Now Playing post before it reaches `play_next.wait()`: a song that ends on
its own in between, or that a command stops while its start transaction is still to land,
stays parked until the loop gets there. The delete itself is also a wait, and so is a
teardown's. The cause is marked when the process dies while Redis parks a song that is not
playing and not owed its rest, in one of those windows. The same stale park anywhere else is a
new break. A fix has to send the delete when the song stops, from the `after` callback, landing
after this song's start transaction and before the next one's.

## What it covers

Last confirmed to describe the code at commit **96ad19af**.

| File | Covered |
|---|---|
| `src/guild_queue.py` | `GuildQueue` |
| `src/musicplayer.py` | `start`, `_restore_state`, `loop`, `_prefetch_next_song`, `ensure_prefetch`, `settle_prefetch`, `_cancel_prefetch`, `_neutralize_prefetch`, `_restart_prefetch`, `_retire_failed_dequeue`, `interject`, the stream retry, the history row, `still_live`, `stop_if_live`, `unpark_live`, `stop_live`, `removal_tier`, `_remove_from_queue`, and the `queue_*` methods |
| `src/musicbot.py` | `get_mp`, `cleanup`, `cog_before_invoke`, `cog_after_invoke`, `validate_commands`, and the join a cold `-play` starts |
| `src/play_placement.py` | `PlayRegistry`: the place lock and its time limit, dropped requests, `retire_player`, `cancel_join` |
| `src/play_pipeline.py` | run whole by the session scenarios; the others copy by hand, into `COMMANDS` in `check.py`, the order in which it settles the prefetch, takes the place lock and inserts |
| `src/recovery.py` | `restore_guild` with its lock, and `VoiceWatchdog` with its countdown |
| `src/redis_client.py` | `_guild_op`, the `GuildRedisStore` methods that write the queue or park the playing song, `clear_song_end_state`, `clear_connection`, `push_history`, the recovery lock and `get_playback_snapshot` |
| `src/guild_state.py` | reading back the parked song and saved entries, an older release's included |
| `src/util.py` | `cancel_task` |
| `src/commands/` | run whole by the session scenarios: `play`, `stop`, `resume`, `pause`, `skip`, `replay`, `clear`, `join`. `restart_current` of `restart`. Copied by hand into `COMMANDS`: the queue half of `remove` (`<link>` scores its tier under the place lock and removes after releasing it; `--pos` takes no lock) and of `jump` (removes `1..N-1` with `through=N`, then `stop_live` on the song read before the removal unless #1 was starting) |

To see whether it needs another look:

```bash
git log --oneline 96ad19af..HEAD -- src/guild_queue.py src/musicplayer.py src/musicbot.py src/play_placement.py src/play_pipeline.py src/recovery.py src/redis_client.py src/guild_state.py src/util.py src/commands
```

The check runs the real code, so most changes need no edit here. Read those commits for a
new wait, a new Redis command, or a changed order in `play_pipeline.py`, `commands/remove.py`
or `commands/jump.py`. Move the commit above forward only after you have done that and the
check describes the new code. If it has fallen far behind, use
`/maintain-formal-verification-skill`.

**Bounds.** One server, one listener. Queues of 1 to 5 songs. One or two commands at a time,
three with `--full`, plus `-play playlist`, `-play new`, `-clear`, `-shuffle` together, the
four that left the bot idle before finding 3 was fixed. Each scenario's name says what may go
wrong in it, and each of those happens once: a failed lookup (twice where it says two), a
failed Redis command, a refused stream, an error in the loop, a voice drop, a disconnect, a
join that times out. A timer runs out once: the place lock's limit, the start transaction's,
the idle timeout or the alone countdown, whichever is next. Where everyone leaves, two do,
except beside two `-play` commands. The process dies once, or twice where it says so, at any
point where the bot waits on the outside world. Whole commands run in pairs with nothing
else going wrong; beside a fault, one runs at a time, and `--full` adds pairs.

**Assumed.** Events land while the bot is waiting. The scenarios marked `events may
overlap` also land a second event up to 12 scheduler passes into its reaction. `-shuffle`
always reverses. When the process dies, a queue write it sent applied if the bot was waiting
for its reply, and did not if it was waiting to send it. Any other Redis command never fails,
and lands at once unless the scenario says each step as a song ends takes time. The song the
crash cut off owes its rest as one play; the position it resumes from is not checked, nor
what a history row says beyond which play it is for.

**Not covered, and where it is.**

| Not covered | Why, and what covers it |
|---|---|
| A real ffmpeg, Redis, yt-dlp or Discord | They keep their own clocks, and this check has to choose the order of every event. `just test-ffmpeg` and `just test-redis` run the first two; the live run does the rest |
| `-remove` and `-jump` from the message down, and `-remove` matching a request still being placed | Only the queue half is copied here; `tests/commands/` runs the bodies |
| Saved queues expiring, and Discord reconnecting mid-session so that `on_ready` fires again | No key expires here, and `restore_guild` runs once per process |
| The settings and the Now Playing card a restart reads, a requester who has left the server, the history outbox | None of them changes which song plays |

A search stops at the first break on each path, so it says nothing about what follows one.
The exceptions are the breaks that leave the count of owed songs standing, such as a missing
message, history row or preload; `goes_on` marks them in `check.py`.

## Changing the check

`world.py` runs the bot and stands in for everything outside it. `check.py` holds the
commands, scenarios, promises and the search.

- **New wait on something outside** (network, thread, process): stand in for it in
  `world.py` and let the search decide when it ends, with `world.outside(name, outcomes)`.
- **New command on the queue:** add it to `COMMANDS`, or to `SESSION` if it begins, holds or
  ends a session.
- **Changed promise:** edit `promises()`, and name the docstring, test or changelog line that
  says the change is intended.
- **New state:** `HARNESS BUG` means `World.state()` left something out, so two different
  situations were taken for one. The search compares 1 in 128 of the states it merges; raise
  `key[0] < 2` in `explore()` to 64 to compare 1 in 4 after changing `world.py`.
- **Fixed a finding:** delete its line in `FINDINGS`, its cause in `world.py` with the
  `blame()` that marks it, and its row above.
- **Leaving a new finding open:** name its cause in `world.py`, call `blame()` with the songs
  it happened to where it happens, add it to `FINDINGS`, name it where `promises()` judges the
  promise it breaks, and describe it above. Blame the cause, never the symptom.

Then check that it can still fail. In a scratch worktree, make one of these breaks, run the
check with the filter beside it, see a `NEW BREAK`, and undo it. Each takes seconds to eight
minutes.

| Break | `--only=` |
|---|---|
| `GuildQueue.put_front`: change `if self._cursor or self._mirror_dirty:` to `if self._mirror_dirty:` | `queue ABC, a song may fail to load; -play --n` |
| `_prefetch_next_song`: delete `self.queue.requeue_front(source)` | the same |
| `_neutralize_prefetch`: delete the line that hands `song.cleanup` to a thread | the same |
| `GuildQueue.remove_positions`: change `pos > self._cursor` to `pos >= self._cursor` | `--pos` |
| `queue_remove_positions`: change `wants_head=wants_head` to `wants_head=lambda: False` | `--pos` |
| `_remove_from_queue`: read `wants_head()` once before `await remove(settle)` and have `settle` use that answer | `--pos` |
| `queue_remove`: change `wants_head=lambda: self._claimed_head_matches(needle, tier)` to `wants_head=lambda: False` | `-remove B` |
| `SongQueueEntry.from_crashed_state`: change `persisted=False` to `persisted=True` | `the bot may die` |
| `GuildQueue.restore_entries`: change `self._items.append(item)` to `self._items.appendleft(item)` | `the bot may die` |
| `_restore_state`: change `parked = guild_state.current_song` to `parked = None` | `the bot may die` |
| `loop`: delete the `clear_song_end_state()` after `_cancel_heartbeat_task()` | `the bot may die` |
| `interject`: change `unpark=resume is not None` to `unpark=False` | `the bot may die` |
| `release_recovery_lock`: return at once | `may die and restart twice` |
| `stop_live`: delete `await self.unpark_live(song)` | `-jump` |
| `loop`: delete the `ensure_prefetch()` before `play_next.wait()` | `a song may fail to load; -clear` |
| `loop`: skip the "Failed to load the next song" message | `a song may fail to load` |
| `_write_song_start`: return `True` when it times out | `timers may run out` |
| `interject`: delete `self._skip_history_for = current` | `a stream may be refused; -play --now` |
| `cleanup`: delete `clear_connection()`, the disconnect, the player's cancel, or the history row, one at a time | `whole commands; -play new and -stop` |
| `cleanup`: delete `retire_player()` | `; -play new and -stop` |
| `cleanup`: delete `cancel_join()` | `out of voice; -play new and -stop` |
| `get_mp`: always build a player | `whole commands; -play new and` |
| `_report_dropped`: send nothing | `; -play new and ` |
| `_countdown`: ignore who is in the channel | `everyone may leave` |
| `on_voice_state_update`: change `if len(human_members) == 0:` to `if False:` | `everyone may leave; -pause` |
| `read_queue_entry`: read `played_at` with `d[...]` | `older release` |

Two breaks it does not catch. Deleting `self._generation += 1` from `GuildQueue.clear`: the
cursor reset beside it already refuses the cleared song, and `-clear` also marks the
requests still being looked up. Deleting `self._sync_wake()` from `GuildQueue.get_nowait`:
another `_sync_wake()` runs before the loop's next `get()`, so the stale set never spins it.
