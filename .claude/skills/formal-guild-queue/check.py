"""Run the bot's real queue and playback code through every order of outside events,
for each scenario below, and report the shortest sequence that breaks a promise.

SKILL.md says what the promises are for and how to read a failure.
"""

import argparse
import collections
import dataclasses
import itertools
import logging
import multiprocessing
import sys
import time
import warnings
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Optional

logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore")

import world  # noqa: E402
import src.commands.restart as restart_command  # noqa: E402
import src.guild_queue as guild_queue  # noqa: E402
from world import Player, World, label, song  # noqa: E402

# ── Commands, as the cog runs them ───────────────────────────────────────────────
# Each is the queue half of the command: the resolve before it and the reply after
# it touch no queue state. `w.place` stands for PlayRegistry.place, the per-guild lock
# every -play insert takes.


async def play(w: World, mp: Player) -> None:
    async with w.place:
        if not mp.retired:
            await mp.queue_put(w.new("new"))


async def play_list(w: World, mp: Player) -> None:
    async with w.place:
        if not mp.retired:
            tracks = [w.new(n) for n in "PQRS"]
            await mp.queue_put(tracks, prefetch=False)


async def play_next(w: World, mp: Player) -> None:
    await mp.settle_prefetch()
    async with w.place:
        if not mp.retired:
            await mp.queue_put_next(w.new("next"))


async def play_now(w: World, mp: Player) -> None:
    await mp.settle_prefetch()
    async with w.place:
        if mp.retired:
            return
        item = w.new("now")
        if await mp.interject(item, w.voice) is None:
            await mp.queue_put_next([item], prefetch=False)


async def clear(w: World, mp: Player) -> None:
    await mp.queue_clear()


async def shuffle(w: World, mp: Player) -> None:
    await mp.queue_shuffle()


async def _remove_needle(w: World, mp: Player, text: str) -> None:
    # As commands/remove.py drives it: score the whole guild between puts (under the
    # place lock, PlayRegistry.between_puts), then remove at that tier.
    parsed = guild_queue.remove_matcher(text)
    async with w.place:
        tier = mp.removal_tier(parsed)
    if tier is not None:
        await mp.queue_remove(parsed, tier)


async def remove(w: World, mp: Player) -> None:
    await _remove_needle(w, mp, "https://song/B")


async def remove_a(w: World, mp: Player) -> None:
    await _remove_needle(w, mp, "https://song/A")


async def remove_pos1(w: World, mp: Player) -> None:
    await mp.queue_remove_positions((1,))


async def remove_pos2(w: World, mp: Player) -> None:
    await mp.queue_remove_positions((2,))


async def remove_pos12(w: World, mp: Player) -> None:
    await mp.queue_remove_positions((1, 2))


async def jump2(w: World, mp: Player) -> None:
    # As commands/jump.py drives it: no place lock; #1 removed with #2 judged in the
    # same hold, then the song read before the removal unparked and stopped, only
    # while still live.
    current = mp.current_song
    if current is None or mp.queue.display_size() < 2:
        return
    outcome = await mp.queue_remove_positions(range(1, 2), through=2)
    if not (outcome.missing or outcome.starting):
        await mp.stop_live(current, w.voice)


COMMANDS: dict[str, Callable[[World, Player], Any]] = {
    "-play new": play,
    "-play playlist": play_list,
    "-play --next next": play_next,
    "-play --now now": play_now,
    "-clear": clear,
    "-shuffle": shuffle,
    "-remove B": remove,
    "-remove A": remove_a,
    "-remove --pos 1": remove_pos1,
    "-remove --pos 2": remove_pos2,
    "-remove --pos 1 2": remove_pos12,
    "-jump 2": jump2,
}


async def restart(w: World, mp: Player) -> None:
    await restart_command.restart_current(
        mp, w.voice, requester=world._USER, queued_at=0.0, queue_position=0
    )


async def stop(w: World, _: Player) -> None:
    await w.cog.cleanup(w.guild)


# Judged for the history row: what stops a song, or takes its rest off the queue.
ENDINGS = {
    **{c: COMMANDS[c] for c in ("-play --now now", "-clear", "-remove A", "-jump 2")},
    "-restart": restart,
    "-stop": stop,
}


def typed(name: str, **kwargs: str) -> Callable[[World, Player], Any]:
    """A command run whole: its hooks, its checks and the body the user's message
    reaches. {new} in an argument is a song nobody asked for before."""

    async def body(w: World, _: Player) -> None:
        said = {k: v.format(new=w.name("new")) for k, v in kwargs.items()}
        await w.invoke(name, **said)

    return body


# The commands that begin, hold or end a session, in session scenarios only.
SESSION: dict[str, Callable[[World, Player], Any]] = {
    "-play new": typed("play", url="{new}"),
    "-play --next new": typed("play", url="--next {new}"),
    "-play --now new": typed("play", url="--now {new}"),
    "-stop": typed("stop"),
    "-resume": typed("resume"),
    "-pause": typed("pause"),
    "-skip": typed("skip"),
    "-replay": typed("replay"),
    "-clear": typed("clear"),
    "-join": typed("join"),
}

# ── Scenarios ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True, kw_only=True)
class Scenario:
    commands: tuple[str, ...]
    songs: str = "ABC"
    session: bool = False  # the commands are SESSION's; a restart has to join voice
    away: bool = False  # the bot starts out of voice, its last queue saved
    parked: bool = False  # and the first song is the one a crash cut off
    older: bool = False  # the songs were saved by an older release
    restored: bool = False  # the first song came back from a crash, so is not in Redis
    lazy: bool = False  # the songs after the first are playlist tracks, not looked up
    slow: bool = False  # whether the steps as a song ends each take a round trip
    gaps: int = 0  # how many scheduler passes into the bot's reaction an event may land
    # How many times each thing outside may go wrong.
    bad_songs: int = 0  # a lookup fails
    redis_faults: int = 0  # a Redis command is refused or loses its reply
    errors: int = 0  # the loop raises as a song ends
    dead: int = 0  # YouTube refuses a stream
    crashes: int = 0  # the bot process dies and is restarted
    blind: int = 0  # a restart fails to read the saved queue
    time: int = 0  # the clock reaches the bot's next timer
    drops: int = 0  # the voice connection drops
    ejects: int = 0  # someone disconnects the bot
    leaves: int = 0  # everyone leaves the voice channel
    bad_joins: int = 0  # a voice handshake never completes

    def __str__(self) -> str:
        notes = {
            "whole commands": self.session,
            "the bot is out of voice": self.away,
            "the first song cut off by a crash": self.parked,
            "saved by an older release": self.older,
            "first song restored after a crash": self.restored,
            "playlist tracks not looked up yet": self.lazy,
            "a song may fail to load": self.bad_songs,
            "a Redis command may fail": self.redis_faults,
            "events may overlap": self.gaps,
            "two lookups may fail": self.bad_songs > 1,
            "the loop may raise as a song ends": self.errors,
            "the restart's read may fail": self.blind,
            "a stream may be refused": self.dead,
            "each step as a song ends takes time": self.slow,
            "timers may run out": self.time,
            "voice may drop": self.drops,
            "the bot may be disconnected": self.ejects,
            "everyone may leave": self.leaves,
            "a join may time out": self.bad_joins,
            "the bot may die and restart": self.crashes == 1,
            "the bot may die and restart twice": self.crashes == 2,
        }
        said = "".join(f", {text}" for text, on in notes.items() if on)
        return (
            f"queue {self.songs}{said}; {' and '.join(self.commands) or 'no command'}"
        )

    def start(self) -> World:
        known = SESSION if self.session else {**COMMANDS, **ENDINGS}
        commands: dict[str, Any] = {}
        for c in self.commands:
            commands[c if c not in commands else f"{c} again"] = known[c]
        songs = [
            song(
                c,
                persisted=not (self.restored and i == 0),
                lazy=self.lazy and i > 0,
            )
            for i, c in enumerate(self.songs)
        ]
        allowance = {
            world.FAILS: self.bad_songs,
            world.REFUSED: self.redis_faults,
            world.LOST: self.redis_faults,
            world.ERROR: self.errors,
            world.DEAD: self.dead,
            world.CRASH: self.crashes,
            world.BLIND: self.blind,
            world.TIME: self.time,
            world.DROP: self.drops,
            world.EJECT: self.ejects,
            world.LEAVE: self.leaves,
            world.NO_JOIN: self.bad_joins,
        }
        return World(
            songs,
            commands,
            allowance,
            slow=self.slow,
            session=self.session,
            away=self.away,
            parked=self.parked,
            older=self.older,
        )


def scenarios(full: bool) -> list[Scenario]:
    def sets(size: int, pick: Any, **more: Any) -> list[Scenario]:
        return [
            Scenario(commands=c, songs="ABCDE" if "-shuffle" in c else "ABC", **more)
            for c in pick(COMMANDS, size)
        ]

    again = itertools.combinations_with_replacement
    both = {"bad_songs": 1, "redis_faults": 1}
    dies = {"crashes": 1}
    found = [
        *sets(1, again, **both),
        *sets(1, again, **both, restored=True),
        *sets(1, again, **both, lazy=True),
        *sets(1, again, gaps=12),
        *sets(2, again, bad_songs=1),
        *sets(2, again, redis_faults=1),
        Scenario(
            songs="A", commands=("-play playlist", "-play new", "-clear", "-shuffle")
        ),
        *sets(0, again, **dies),
        *sets(1, again, **dies),
        *sets(1, again, **dies, restored=True),
        *sets(1, again, **dies, lazy=True),
        *sets(1, again, **dies, bad_songs=1),
        *sets(0, again, bad_songs=2),
        *sets(1, again, bad_songs=2),
        *sets(0, again, errors=1),
        *sets(1, again, errors=1),
        *sets(1, again, **dies, blind=1),
        *(
            Scenario(
                commands=("-play new", c), songs="A", blind=1, redis_faults=1, **dies
            )
            for c in ("-play --next next", "-shuffle")
        ),
        *(Scenario(commands=c, songs="AB", dead=1) for c in again(ENDINGS, 2)),
        *(Scenario(commands=(c,), songs="AB", errors=1) for c in ENDINGS),
        *(Scenario(commands=(c,), songs="AB", dead=1, gaps=12) for c in ENDINGS),
        Scenario(commands=("-play --now now", "-stop"), songs="A", dead=1, gaps=12),
        *sets(0, again, **dies, dead=1),
        *(
            Scenario(commands=(c,), songs="AB", dead=1, **dies)
            for c in (*COMMANDS, "-restart")
        ),
        *(
            Scenario(commands=c, songs="A", dead=1, slow=True)
            for c in again(ENDINGS, 2)
        ),
        *(Scenario(commands=(c,), songs="AB", slow=True, **dies) for c in ENDINGS),
        Scenario(commands=(), songs="AB", dead=1, slow=True, **dies),
        Scenario(commands=("-play new",), songs="AB", bad_songs=2, **dies),
    ]
    found += sessions(full)
    if full:
        found += sets(2, again, **both)
        found += sets(1, again, **both, gaps=12) + sets(2, again, gaps=12)
        found += sets(3, itertools.combinations)
        found += sets(1, again, **dies, redis_faults=1) + sets(2, again, **dies)
        found += sets(1, again, crashes=2)
    return [*dict.fromkeys(found)]


def sessions(full: bool) -> list[Scenario]:
    """The scenarios that begin, hold and end a voice session."""

    def each(pick: Any, size: int, **more: Any) -> list[Scenario]:
        return [Scenario(commands=c, session=True, **more) for c in pick(SESSION, size)]

    again = itertools.combinations_with_replacement
    cold = {"songs": "A", "away": True}
    found = [
        *each(again, 2, songs="A"),
        *each(again, 2, **cold),
        # Time passing, voice going, people going, as a song plays and as one starts.
        *each(again, 1, songs="AB", time=1),
        *each(again, 1, songs="AB", drops=1),
        *each(again, 1, songs="AB", ejects=1),
        *each(again, 1, songs="AB", leaves=1, time=2),
        *each(again, 1, **cold, drops=1),
        *each(again, 1, **cold, ejects=1),
        *each(again, 1, **cold, leaves=1, time=1),
        Scenario(
            commands=("-play --now new", "-join"), session=True, songs="A", ejects=1
        ),
        *each(again, 1, **cold, bad_songs=1),
        *each(again, 1, songs="A", bad_songs=1),
        *each(again, 1, songs="A", redis_faults=1),
        *each(again, 1, songs="A", dead=1),
        *each(again, 1, songs="A", slow=True),
        # A restart, which has to join voice; killed twice; what it reads back.
        *each(again, 1, songs="A", crashes=1, bad_joins=1),
        *each(again, 1, songs="A", crashes=1, slow=True),
        *each(again, 0, songs="AB", crashes=1, leaves=1, time=1),
        *each(again, 0, songs="AB", crashes=2),
        *each(again, 0, songs="AB", crashes=1, blind=1),
        *each(again, 1, songs="AB", away=True, parked=True, bad_joins=1),
        *each(again, 1, songs="AB", away=True, parked=True, older=True),
        *each(again, 1, songs="AB", parked=True, older=True),
    ]
    if full:
        found += each(again, 2, songs="AB") + each(again, 2, songs="A", ejects=1)
        found += each(again, 2, songs="A", drops=1)
        for c in again(SESSION, 2):
            # Two of the -play commands pass LIMIT with a second timer.
            timers = 1 if all(name.startswith("-play") for name in c) else 2
            found.append(
                Scenario(commands=c, session=True, songs="A", leaves=1, time=timers)
            )
        found += each(again, 2, songs="A", crashes=1, bad_joins=1)
        found += each(again, 2, **cold, bad_joins=1)
        found += each(again, 1, songs="A", crashes=2)
    return found


# ── The promises ─────────────────────────────────────────────────────────────────

ONCE = "Every queued song plays exactly once, unless it was removed or failed to load."
DRAINS = "The bot never sits idle with a song in its queue."
SAVED = "The queue saved in Redis is the queue in memory, or is flagged for a rewrite."
TELLS = (
    "A song leaves the queue only by starting, by failing with a message in the channel,"
    " or by a command."
)
SOUND = "The queue and player code raises nothing unexpected."
REMOVES = "-remove takes out every song it names, except one that is starting to play."
RESTORES = "A restart queues what Redis saved, in order, the parked song first."
RESTARTS = (
    "Across a restart every queued song still plays once, and the song the crash"
    " cut off plays its rest once."
)
HISTORY = "Each play someone heard has exactly one history row."
KEEPS = "Saved songs a restart could not read stay saved."
STOPS = "When a session ends the bot leaves voice and plays nothing more."
STAYS = "When a session ends its queue stays saved."
COMPANY = "The bot leaves for being alone only while it is alone."
ALONE = "Alone in voice, the bot is counting down to leave."
ONE_PLAYER = "A server has one player."
ANSWERS = "A -play queues its song or says why not."
PREPARES = "While a song plays the next one is ready, unless it failed to load."
ENDS = "Every ffmpeg process started ends, or belongs to the next song."
CLEARS = "A song does not come back after a -clear."

# Open findings, by cause: what the bot does wrong today, and its name in SKILL.md.
FINDINGS: dict[str, str] = {
    world.STALE_PARK: "finding 5",
    world.SILENT: "finding 7",
    world.SHIFTED: "finding 8",
    world.EATEN: "finding 9",
    world.DEAF: "finding 10",
    world.VOICELESS: "finding 11",
    world.TWO_PLAYERS: "finding 12",
    world.CLEARED_RETRY: "finding 13",
    world.UNREADY: "finding 14",
    world.LEFTOVER: "finding 15",
    world.UNSAVED_HEAD: "finding 16",
    world.ERROR_ROW: "finding 17",
    world.FLUSHED_TWICE: "finding 18",
    world.STOP_ROW: "finding 19",
    world.OVERLAP: "finding 20",
    world.CUT_SHORT: "finding 21",
    world.UNANSWERED: "finding 22",
    world.LOCKED: "finding 23",
    world.ROW_CUT_OFF: "finding 24",
    world.RETIRE_CUT_OFF: "finding 25",
    world.UNSAVED_RETRY: "finding 26",
    world.EARLY_REST: "finding 27",
    world.UNSTARTED: "finding 28",
    world.INSERT_CUT_OFF: "finding 29",
    world.OUTLIVED: "finding 30",
    world.EARLY_ROW: "finding 31",
    world.AUTHOR_LEFT: "finding 32",
    world.EMPTY_ROOM: "finding 33",
}
# The ones that lose a song.
LOSES = (world.SHIFTED, world.VOICELESS, world.UNSAVED_HEAD, world.UNSAVED_RETRY)


@dataclasses.dataclass(frozen=True)
class Break:
    """A broken promise. `cause` names the open finding behind it, None when it is
    new. Nothing after a break is judged on its path, unless `goes_on`: the count of
    what is owed still stands."""

    promise: str
    how: str
    cause: Optional[str] = None
    goes_on: bool = False


def history(w: World) -> Iterator[Break]:
    """Plays with the wrong number of rows. A play the process died in is not judged,
    unless the next process plays its rest."""
    name = {(s.played_at, s.webpage_url): s.title for s in w.sounds}
    for play, count in w.rows.items():
        if count > 1:
            title = name.get(play, str(play))
            twice = (
                world.FLUSHED_TWICE,
                world.ROW_CUT_OFF,
                world.STALE_PARK,
                world.EARLY_ROW,
                world.CUT_SHORT,
            )
            cause = w.blamed_for(title, *twice)
            yield Break(HISTORY, f"{title} has {count} rows", cause, goes_on=True)
    if w.quiet():
        rest = w.redis.plays_owed()
        if w.mp is not None:
            rest |= {(i.played_at, i.webpage_url) for i in w.queue._items}
        for s in w.sounds[w.sounds_then :]:
            play = (s.played_at, s.webpage_url)
            if world.heard(s) and play not in rest and play not in w.landed:
                known = (
                    world.ERROR_ROW,
                    world.STOP_ROW,
                    world.CUT_SHORT,
                    world.EARLY_REST,
                    world.RETIRE_CUT_OFF,
                )
                cause = w.blamed_for(s.title, *known)
                # Its rest was to write the row.
                cause = cause or w.blamed_for(f"{s.title} (rest of it)", *LOSES)
                if w.mp is None and world.DEAF in w.blamed:
                    cause = world.DEAF  # the teardown writes it once the loop ends
                yield Break(HISTORY, f"{s.title} was heard and has no row", cause, True)


def ffmpeg(w: World) -> Iterator[Break]:
    """Processes still running that nothing will play."""
    playing = w.voice.song if w.voice is not None else None
    mp = w.mp
    ready = world.prepared(mp) if mp is not None else None
    for s in w.streams:
        if s is playing or (s is ready and mp.queue.claim_outstanding()):
            continue
        ended = [p for p in w.players if p.over]
        cause = None
        if any(p.current_song is s for p in ended):
            cause = world.UNSTARTED
        elif s is ready or (ended and s in w.preloads):
            cause = world.LEFTOVER
        cause = w.blamed_for(label(s.queued), world.SHIFTED, world.VOICELESS) or cause
        yield Break(ENDS, f"ffmpeg for {s.title} is still running", cause, goes_on=True)


def judge(w: World) -> Iterator[Break]:
    """Every promise this state breaks. Two sessions at once break any of them."""
    for b in promises(w):
        if b.cause is None and world.OVERLAP in w.blamed:
            if b.promise != SOUND or "Already playing audio" in b.how:
                b = dataclasses.replace(b, cause=world.OVERLAP)
        yield b


def promises(w: World) -> Iterator[Break]:
    if world.CRASHES:
        yield Break(SOUND, world.CRASHES[0])
        return
    for name, task in w.running.items():
        if task.done() and not task.cancelled() and task.exception() is not None:
            yield Break(SOUND, f"{name} raised {task.exception()!r}")
            return
    live = [
        p for p in w.players if not (p.over or p.retired or p._player.done())
    ]  # fmt: skip
    if len(live) > 1:
        cause = world.TWO_PLAYERS if world.TWO_PLAYERS in w.blamed else None
        yield Break(ONE_PLAYER, f"{len(live)} players are running", cause)
        return
    if w.after_end:
        cause = world.DEAF if world.DEAF in w.blamed else None
        yield Break(STOPS, f"{w.after_end[0]} started after the session ended", cause)
        return
    if world.AUTHOR_LEFT in w.blamed:
        yield Break(SOUND, "-join raised AssertionError", world.AUTHOR_LEFT, True)
    if w.stranded:
        how = "a join outlived its session, and took or left the bot in voice"
        yield Break(STOPS, how, world.OUTLIVED if world.OUTLIVED in w.blamed else None)
        return
    if w.walked_out:
        yield Break(COMPANY, "it left with someone there")
    if w.waits_for_nobody() and not any(not e.reply.done() for e in w.waiting):
        cause = world.EMPTY_ROOM if world.EMPTY_ROOM in w.blamed else None
        yield Break(ALONE, "nobody is there and it stays", cause, True)
    yield from history(w)
    quiet, idle = w.quiet(), not any(not e.reply.done() for e in w.waiting)
    if idle and not (w.voice is not None and w.voice.song and w.voice.stopped):
        yield from ffmpeg(w)
    if w.defied:
        yield Break(
            CLEARS, f"{w.defied[0]} came back", world.CLEARED_RETRY, goes_on=True
        )
    if w.asked and not w.under_way("-play"):
        names = sorted(w.asked)
        cause = w.blamed_for(names[0], world.UNANSWERED)
        yield Break(ANSWERS, f"{', '.join(names)} was asked for, no reply", cause, True)
    shifted = world.SHIFTED if world.SHIFTED in w.blamed else None
    mp = w.mp
    if mp is None:
        yield from between_sessions(w, quiet)
        return
    if mp._player.done():
        yield Break(SOUND, "the playback loop stopped")
        return
    if w.blinded:
        yield from unread(w, quiet)
        return
    if w.misrestored:
        yield Break(RESTORES, w.misrestored)
    q = mp.queue
    if not q._mutex.locked() and not q.mirror_dirty and mp._restore_complete.is_set():
        memory = [label(i) for i in q._items if i.persisted]
        if memory != w.on_redis():
            yield Break(SAVED, f"memory has {memory}, Redis has {w.on_redis()}")
    if w.kept:
        yield Break(REMOVES, f"-remove kept {w.kept[0]}", shifted)
    # After a crash the count includes what it owes; see World._owed_across_the_crash.
    once = RESTARTS if w.runs > 1 else ONCE
    for name, count in w.plays.items():
        if count + w.gone[name] > w.queued[name]:
            how = f"{name} was owed {w.queued[name]} plays and played {count}"
            if w.gone[name]:
                how = f"{name} was removed and played anyway"
            stale = w.blamed_for(name, world.STALE_PARK)
            yield Break(once, how, shifted or stale)
    if idle and w.voice is not None and w.voice.can_end() and not w.voice.stopped:
        yield from unready(w)
    if quiet and mp._restore_complete.is_set() and mp._playback_gate.is_set():
        if w.memory():
            how = f"the bot is idle with {w.memory()} still in the queue"
            yield Break(DRAINS, how, shifted)
            return
        for name in w.owed():
            how = f"{name} never played; the bot is idle"
            yield Break(once, how, shifted or w.blamed_for(name, *LOSES))
        yield from untold(w)


def unready(w: World) -> Iterator[Break]:
    """The next song is not loaded, though nothing is being loaded."""
    waiting = w.memory()
    if waiting and world.prepared(w.mp) is None and waiting[0] not in w.failed:
        cause = w.blamed_for(waiting[0], world.INSERT_CUT_OFF)
        cause = cause or (world.UNREADY if w.primed else None)
        yield Break(PREPARES, f"{waiting[0]} is next", cause, goes_on=True)


def untold(w: World) -> Iterator[Break]:
    """Songs the bot gave up on, and fewer messages than that in the channel."""
    if w.gave_up.total() > w.told:
        names = ", ".join(sorted(name for name, _ in w.gave_up))
        loudly = sum(n for (_, silently), n in w.gave_up.items() if not silently)
        yield Break(
            TELLS,
            f"{names} went without playing, messages sent: {w.told}",
            world.SILENT if loudly <= w.told else None,
            goes_on=True,
        )


def between_sessions(w: World, quiet: bool) -> Iterator[Break]:
    """Nobody is playing: the bot is out of voice and the queue is in Redis."""
    if not quiet:
        return
    deaf = world.DEAF if world.DEAF in w.blamed else None
    if w.voice is not None:
        yield Break(STOPS, "the bot is still in voice", deaf)
        return
    if any(not p._player.done() for p in w.players):
        yield Break(STOPS, "the playback loop outlived the session", deaf)
        return
    if w.over and world.CHANNEL in w.redis.state:
        yield Break(STOPS, "a restart would rejoin and play on")
    if w.rejoins and world.CHANNEL in w.redis.state:
        cause = world.LOCKED if world.LOCKED in w.blamed else None
        yield Break(RESTARTS, "the restart did not rejoin", cause)
        return
    lost = w.owed() - collections.Counter(w.saved())
    for name in lost:
        cause = w.blamed_for(name, *LOSES)
        yield Break(STAYS, f"{name} is neither saved nor played", cause)
    yield from untold(w)


def unread(w: World, quiet: bool) -> Iterator[Break]:
    """After a restart that could not read the saved queue, which a -clear empties on
    the user's own say."""
    gone = w.unread - collections.Counter(w.saved()) - (w.plays - w.played_then)
    if gone and "-clear" not in w.running:
        yield Break(KEEPS, f"{', '.join(gone)} went from Redis unplayed", world.EATEN)
        return
    if quiet:
        if w.memory():
            yield Break(DRAINS, f"the bot is idle with {w.memory()} still in the queue")
        new = w.queued - w.queued_then
        for name in new - (w.plays - w.played_then) - (w.gone - w.gone_then):
            yield Break(ONCE, f"{name} never played; the bot is idle")


# ── The search ───────────────────────────────────────────────────────────────────

LIMIT = 500_000  # states per scenario; today's largest has about 210,000


@dataclasses.dataclass(frozen=True)
class Step:
    """`first` happens. `then`, when set, lands `gap` scheduler passes later, before
    the bot has finished reacting to `first`."""

    first: str
    gap: int = 0
    then: Optional[str] = None

    def __str__(self) -> str:
        return self.first + (f", and at once {self.then}" if self.then else "")


Path = tuple[Step, ...]


@dataclasses.dataclass
class Result:
    scenario: Scenario
    states: int
    complete: bool
    found: dict[str, tuple[str, str, list[str]]]  # finding -> promise, how, story
    merged_wrongly: Optional[str]


def replay(scenario: Scenario, path: Sequence[Step]) -> Optional[World]:
    """The scenario with these steps taken, or None if the last could not happen."""
    w = scenario.start()
    for step in path:
        w.fire(step.first)
        if step.then is not None:
            if step.gap and not w.ticks(step.gap) or step.then not in w.events():
                w.close()
                return None
            w.fire(step.then)
        w.settle()
    return w


def explore(scenario: Scenario) -> Result:
    """Breadth first, so the first sequence found for a break is the shortest. Every
    world is closed before the next is built: they share one set of patched modules."""
    result = Result(scenario, 0, False, {}, None)
    start = replay(scenario, ())
    assert start is not None
    seen: dict[bytes, Path] = {start.digest(): ()}
    frontier = [((), start.events())]
    start.close()
    while frontier and len(seen) < LIMIT:
        grown = []
        for path, events in frontier:
            steps = [Step(e) for e in events]
            while steps:
                here = (*path, steps.pop())
                w = replay(scenario, here)
                if w is None:
                    continue
                key, verdicts, after = w.digest(), list(judge(w)), w.events()
                w.close()
                if scenario.gaps and here[-1].then is None:
                    steps.extend(overlaps(scenario, path, here[-1].first))
                if key in seen:
                    # Compares a fixed 1 in 128 states with the state it is taken for.
                    if key[0] < 2 and not verdicts and not result.merged_wrongly:
                        result.merged_wrongly = differ(scenario, here, seen[key])
                    continue
                seen[key] = here
                for b in verdicts:
                    name = FINDINGS[b.cause] if b.cause else b.promise
                    if name not in result.found:
                        story = tell(scenario, here)
                        result.found[name] = (b.promise, b.how, story)
                    if b.how == world.FROZE:  # each one costs seconds to reach
                        result.complete = True
                        return result
                if all(b.goes_on and b.cause for b in verdicts):
                    grown.append((here, after))
        frontier = grown
    result.states, result.complete = len(seen), not frontier
    return result


def overlaps(scenario: Scenario, path: Path, first: str) -> list[Step]:
    """Every event that can land while the bot is still reacting to `first`."""
    w = replay(scenario, path)
    assert w is not None
    w.fire(first)
    steps = []
    for gap in range(scenario.gaps):
        if gap and not w.ticks(1):
            break
        steps.extend(Step(first, gap, e) for e in w.events())
    w.close()
    return steps


def differ(scenario: Scenario, one: Path, other: Path) -> Optional[str]:
    """Where two states World.state() calls equal go on to behave differently."""
    nexts = []
    for path in (one, other):
        w = replay(scenario, path)
        assert w is not None
        events = w.events()
        w.close()
        reached = {}
        for event in events:
            w = replay(scenario, (*path, Step(event)))
            assert w is not None
            reached[event] = w.digest()
            w.close()
        nexts.append(reached)
    if nexts[0] == nexts[1]:
        return None
    event = next(
        e for e in {**nexts[0], **nexts[1]} if nexts[0].get(e) != nexts[1].get(e)
    )
    return f"after {[str(s) for s in one]} or {[str(s) for s in other]}, then {event}"


def tell(scenario: Scenario, path: Path) -> list[str]:
    """The path, one line per event, with the queue after each."""
    lines = []
    for n in range(len(path) + 1):
        w = replay(scenario, path[:n])
        assert w is not None
        queue = w.mp.queue if w.mp is not None else None
        claimed = queue._cursor if queue is not None else 0
        memory = [f"({m})" if i < claimed else m for i, m in enumerate(w.memory())]
        parked = w.redis.parked()
        lines.append(
            f"{n:>3}. {str(path[n - 1]) if n else 'start':<48}"
            f" {f'memory [{" ".join(memory)}]' if queue is not None else 'no player'}"
            f"  Redis [{' '.join(w.on_redis())}]"
            f"{f' parked {parked}' if parked else ''}"
            f"{'  flagged' if queue is not None and queue.mirror_dirty else ''}"
        )
        w.close()
    return lines


# ── The report ───────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="also the slow scenarios")
    parser.add_argument("--only", default="", help="scenarios whose name has this text")
    parser.add_argument("--known", action="store_true", help="show open findings too")
    parser.add_argument(
        "--jobs", type=int, default=8, help="worker processes, 8 if unset"
    )
    args = parser.parse_args()

    print(f"Checking {world.SRC}", flush=True)
    jobs = [s for s in scenarios(args.full) if args.only in str(s)]
    # Slowest first, so no long one is left running alone at the end.
    jobs.sort(key=lambda s: (len(s.commands), len(s.songs), str(s)), reverse=True)
    began = time.monotonic()
    states = 0
    failed = False
    found: dict[str, list[tuple[Scenario, tuple[str, str, list[str]]]]] = {}
    spawn = multiprocessing.get_context("spawn")
    with spawn.Pool(args.jobs, initializer=world.install) as pool:
        for n, r in enumerate(pool.imap_unordered(explore, jobs), 1):
            states += r.states
            if sys.stderr.isatty():
                print(f"\r{n} of {len(jobs)} scenarios", end="", file=sys.stderr)
            if not r.complete:
                failed = True
                print(f"UNFINISHED: {r.scenario} has more than {LIMIT:,} states.")
            if r.merged_wrongly:
                failed = True
                print(
                    "HARNESS BUG: World.state() leaves out something the bot uses, so"
                    f" sequences were skipped.\n  {r.scenario}: {r.merged_wrongly}"
                )
            for cause, story in r.found.items():
                found.setdefault(cause, []).append((r.scenario, story))
    open_findings = [*FINDINGS.values()]
    for cause in sorted(found):
        # The easiest to follow: one event at a time, then the fewest of them.
        scenario, (promise, how, story) = min(
            found[cause], key=lambda f: (f[0].gaps, len(f[1][2]), str(f[0]))
        )
        new = cause not in open_findings
        failed |= new
        if new or args.known:
            print(f"\n{'NEW BREAK' if new else cause.upper()}: {promise}\n  {how}")
            print(f"  in {scenario} (and {len(found[cause]) - 1} more scenarios)")
            print("\n".join(story))
    print(
        f"\n{len(jobs)} scenarios, {states:,} states, {time.monotonic() - began:.0f} s"
    )
    trusted = not failed and not args.only  # a new break can hide a known one
    for name in open_findings:
        if name in found:
            print(f"{name}: still happens, in {len(found[name])} scenarios")
        elif trusted:
            failed = True
            print(f'{name}: GONE. See "Fixed a finding" in SKILL.md.')
    print("FAILED" if failed else "PASSED: nothing new")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
