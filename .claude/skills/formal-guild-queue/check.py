"""Run the bot's real queue and playback code through every order of outside events,
for each scenario below, and report the shortest sequence that breaks a promise.

SKILL.md says what the promises are for and how to read a failure.
"""

import argparse
import dataclasses
import itertools
import logging
import multiprocessing
import sys
import time
import warnings
from collections.abc import Callable, Sequence
from typing import Any, Optional

logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore")

import world  # noqa: E402
import src.guild_queue as guild_queue  # noqa: E402
from world import World, label, song  # noqa: E402

# ── Commands, as the cog runs them ───────────────────────────────────────────────
# Each is the queue half of the command: the resolve before it and the reply after
# it touch no queue state. `w.place` stands for PlayRegistry.place, the per-guild lock
# every -play insert takes.


async def play(w: World) -> None:
    async with w.place:
        await w.mp.queue_put(w.new("new"))


async def play_list(w: World) -> None:
    async with w.place:
        tracks = [w.new(n) for n in "PQRS"]
        await w.mp.queue_put(tracks, prefetch=False)


async def play_next(w: World) -> None:
    await w.mp.settle_prefetch()
    async with w.place:
        await w.mp.queue_put_next(w.new("next"))


async def play_now(w: World) -> None:
    await w.mp.settle_prefetch()
    async with w.place:
        item = w.new("now")
        if await w.mp.interject(item, w.voice) is None:
            await w.mp.queue_put_next([item], prefetch=False)


async def clear(w: World) -> None:
    await w.mp.queue_clear()


async def shuffle(w: World) -> None:
    await w.mp.queue_shuffle()


async def _remove_needle(w: World, text: str) -> None:
    # As commands/remove.py drives it: score the whole guild between puts (under the
    # place lock, PlayRegistry.between_puts), then remove at that tier.
    parsed = guild_queue.remove_matcher(text)
    async with w.place:
        tier = w.mp.removal_tier(parsed)
    if tier is not None:
        await w.mp.queue_remove(parsed, tier)


async def remove(w: World) -> None:
    await _remove_needle(w, "https://song/B")


async def remove_a(w: World) -> None:
    await _remove_needle(w, "https://song/A")


async def remove_pos1(w: World) -> None:
    await w.mp.queue_remove_positions((1,))


async def remove_pos2(w: World) -> None:
    await w.mp.queue_remove_positions((2,))


async def remove_pos12(w: World) -> None:
    await w.mp.queue_remove_positions((1, 2))


async def jump2(w: World) -> None:
    # As commands/jump.py drives it: no place lock; #1 removed with #2 judged in the
    # same hold, then the song read before the removal stopped only while still live.
    current = w.mp.current_song
    if current is None or w.mp.queue.display_size() < 2:
        return
    outcome = await w.mp.queue_remove_positions(range(1, 2), through=2)
    if not (outcome.missing or outcome.starting):
        w.mp.stop_if_live(current, w.voice)


COMMANDS: dict[str, Callable[[World], Any]] = {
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

# ── Scenarios ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True, kw_only=True)
class Scenario:
    commands: tuple[str, ...]
    songs: str = "ABC"
    bad_songs: int = 0  # how many lookups may fail
    redis_faults: int = 0  # how many Redis commands may be refused or lose their reply
    restored: bool = False  # the first song came back from a crash, so is not in Redis
    lazy: bool = False  # the songs after the first are playlist tracks, not looked up
    gaps: int = 0  # how many scheduler passes into the bot's reaction an event may land
    crashes: int = 0  # how many times the bot process may die and be restarted

    def __str__(self) -> str:
        notes = {
            "first song restored after a crash": self.restored,
            "playlist tracks not looked up yet": self.lazy,
            "a song may fail to load": self.bad_songs,
            "a Redis command may fail": self.redis_faults,
            "events may overlap": self.gaps,
            "the bot may die and restart": self.crashes == 1,
            "the bot may die and restart twice": self.crashes == 2,
        }
        said = "".join(f", {text}" for text, on in notes.items() if on)
        return (
            f"queue {self.songs}{said}; {' and '.join(self.commands) or 'no command'}"
        )

    def start(self) -> World:
        commands: dict[str, Any] = {}
        for c in self.commands:
            commands[c if c not in commands else f"{c} again"] = COMMANDS[c]
        songs = [
            song(c, persisted=not (self.restored and i == 0), lazy=self.lazy and i > 0)
            for i, c in enumerate(self.songs)
        ]
        return World(songs, commands, self.bad_songs, self.redis_faults, self.crashes)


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
    ]
    if full:
        found += sets(2, again, **both)
        found += sets(1, again, **both, gaps=12) + sets(2, again, gaps=12)
        found += sets(3, itertools.combinations)
        found += sets(1, again, **dies, redis_faults=1) + sets(2, again, **dies)
        found += sets(1, again, crashes=2)
    return found


# ── The promises ─────────────────────────────────────────────────────────────────

ONCE = "Every queued song plays exactly once, unless it was removed or failed to load."
DRAINS = "The bot never sits idle with a song in its queue."
SAVED = "The queue saved in Redis is the queue in memory, or is flagged for a rewrite."
SOUND = "The queue and player code raises nothing unexpected."
REMOVES = "-remove takes out every song it names, except one that is starting to play."
RESTORES = "A restart queues what Redis saved, in order, the parked song first."
RESTARTS = (
    "Across a restart every queued song still plays once, and the song the crash"
    " cut off plays its rest once."
)


def broken(w: World) -> Optional[tuple[str, str]]:
    """The promise this state breaks, and how, or None."""
    if world.CRASHES:
        return SOUND, world.CRASHES[0]
    for name, task in w.running.items():
        if task.done() and not task.cancelled() and task.exception() is not None:
            return SOUND, f"{name} raised {task.exception()!r}"
    if w.mp._player is not None and w.mp._player.done():
        return SOUND, "the playback loop stopped"
    if w.misrestored:
        return RESTORES, w.misrestored
    q = w.queue
    if not q._mutex.locked() and not q.mirror_dirty:
        memory = [label(i) for i in q._items if i.persisted]
        if memory != w.on_redis():
            return SAVED, f"memory has {memory}, Redis has {w.on_redis()}"
    if w.kept:
        return REMOVES, f"-remove kept {w.kept[0]}"
    # After a crash the count includes what it owes; see World._owed_across_the_crash.
    once = RESTARTS if w.born else ONCE
    for name, count in w.plays.items():
        if count > w.queued[name]:
            return once, f"{name} was owed {w.queued[name]} plays and played {count}"
        if name in w.removed and count == w.queued[name]:
            return once, f"{name} was removed and played anyway"
    if all(e.startswith("user runs ") or e == world.CRASH for e in w.events()):
        if w.memory():
            return DRAINS, f"the bot is idle with {w.memory()} still in the queue"
        gone = w.removed | w.failed
        lost = [n for n in w.queued if n not in gone and w.plays[n] < w.queued[n]]
        if lost:
            return once, f"{', '.join(lost)} never played; the bot is idle"
    return None


# Open findings: what sets each one off, its name in SKILL.md, and the fewest commands
# it takes. A promise broken after that trigger is filed here and not reported as new.
KNOWN: dict[str, tuple[str, int]] = {
    world.STALE_PARK: ("finding 5", 0),
    world.STOPPED_PARK: ("finding 6", 1),
}


def blame(w: World, promise: str) -> str:
    """The open finding behind a broken promise, or the promise itself if it is new."""
    commands = len(w.commands) + len(w.running)
    if promise != SOUND:
        for trigger, (finding, fewest) in KNOWN.items():
            if trigger in w.triggers and commands >= fewest:
                return finding
    return promise


# ── The search ───────────────────────────────────────────────────────────────────

LIMIT = 500_000  # states per scenario; today's largest has about 134,000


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
    found: dict[str, tuple[str, str, list[str]]]  # blame -> promise, how, story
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
                key, verdict, after = w.digest(), broken(w), w.events()
                cause = blame(w, verdict[0]) if verdict else ""
                w.close()
                if scenario.gaps and here[-1].then is None:
                    steps.extend(overlaps(scenario, path, here[-1].first))
                if key in seen:
                    # Compares a fixed 1 in 128 states with the state it is taken for.
                    if key[0] < 2 and verdict is None and not result.merged_wrongly:
                        result.merged_wrongly = differ(scenario, here, seen[key])
                    continue
                seen[key] = here
                if verdict is None:
                    grown.append((here, after))
                elif cause not in result.found:
                    result.found[cause] = (*verdict, tell(scenario, here))
                    if verdict[1] == world.FROZE:  # each one costs seconds to reach
                        result.complete = True
                        return result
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
        claimed = w.queue._cursor
        memory = [f"({m})" if i < claimed else m for i, m in enumerate(w.memory())]
        parked = w.redis.parked()
        lines.append(
            f"{n:>3}. {str(path[n - 1]) if n else 'start':<48}"
            f" memory [{' '.join(memory)}]  Redis [{' '.join(w.on_redis())}]"
            f"{f' parked {parked}' if parked else ''}"
            f"{'  flagged' if w.queue.mirror_dirty else ''}"
        )
        w.close()
    return lines


# ── The report ───────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="also the slow scenarios")
    parser.add_argument("--only", default="", help="scenarios whose name has this text")
    parser.add_argument("--known", action="store_true", help="show open findings too")
    args = parser.parse_args()

    print(f"Checking {world.SRC}", flush=True)
    jobs = [s for s in scenarios(args.full) if args.only in str(s)]
    # Slowest first, so no long one is left running alone at the end.
    jobs.sort(key=lambda s: (len(s.commands), len(s.songs), str(s)), reverse=True)
    began = time.monotonic()
    states = 0
    failed = False
    found: dict[str, list[tuple[Scenario, tuple[str, str, list[str]]]]] = {}
    with multiprocessing.get_context("spawn").Pool(initializer=world.install) as pool:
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
    open_findings = [name for name, _ in KNOWN.values()]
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
