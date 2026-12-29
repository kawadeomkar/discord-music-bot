"""One guild, running the bot's real playback loop and queue on a hand-stepped
event loop.

Real code under check: GuildQueue, GuildRedisStore's queue writes, and MusicPlayer's
loop, prefetch, interject and queue_* methods. Everything outside the process is an
event the search in check.py fires: a Redis reply, a stream lookup finishing, a song
ending, a user running a command. asyncio runs ready callbacks in one fixed order, so
the order of those events is the only freedom the real bot has.
"""

# Objects here stand in for parts of discord.py and asyncio, which pyright cannot see.
# pyright: reportArgumentType=false, reportAssignmentType=false
# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false

import asyncio
import collections
import dataclasses
import hashlib
import json
import os
import signal
import sys
from types import SimpleNamespace
from typing import Any, Callable, Optional

import discord

import src.guild_queue as guild_queue
import src.musicplayer as musicplayer
import src.redis_client as redis_client
import src.util as util
from src.queue_item import QueueObject
from src.youtube import YTDL

# Code whose local variables are part of a state: the bot's, and this directory's.
SRC = os.path.dirname(os.path.abspath(musicplayer.__file__))
OURS = (SRC, os.path.dirname(os.path.abspath(__file__)))
CLOCK = 1_000_000.0


# ── Replacements for what sits outside the bot's process ─────────────────────────


class _NoIO:
    def select(self, timeout: Any = None) -> list[Any]:
        return []

    def close(self) -> None: ...


class StepLoop(asyncio.BaseEventLoop):
    """asyncio's own scheduler with no sockets, no threads and a stopped clock, so no
    timeout ever fires."""

    def __init__(self) -> None:
        super().__init__()
        self._selector = _NoIO()

    def time(self) -> float:
        return 0.0

    def _process_events(self, event_list: Any) -> None: ...

    def _write_to_self(self) -> None: ...

    def run_in_executor(self, executor: Any, func: Any, *args: Any) -> Any:
        done = self.create_future()
        done.set_result(func(*args))
        return done


class Injected(Exception):
    """A failure the search chose: a Redis command or a lookup that did not work."""


# Outcomes that use up a scenario's allowance, and which allowance.
REFUSED, LOST, FAILS = "refused", "reply lost", "fails"


class _Log:
    """Swallows log lines, and keeps any exception logged that the search did not
    inject. The bot logs most exceptions and carries on, so without this a crash in
    the bot, or a hole in this file, would pass for a song that failed to load."""

    def _line(self, *_: Any, **__: Any) -> None:
        error = sys.exception()
        if error is not None and not isinstance(
            error, (Injected, asyncio.CancelledError)
        ):
            CRASHES.append(f"{type(error).__name__}: {error}")

    info = debug = warning = error = exception = _line


CRASHES: list[str] = []


class Redis:
    """The five list commands GuildRedisStore sends to the queue key. A new command on
    that key raises, so this file cannot fall behind the store silently. Commands on
    other keys succeed and store nothing."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.queue: list[bytes] = []

    def pipeline(self, transaction: bool = True) -> _Pipe:
        return _Pipe(self)

    async def lpop(self, *a: Any) -> Any:
        return (await self.run([("lpop", a, {})]))[0]

    async def delete(self, *a: Any) -> Any:
        return (await self.run([("delete", a, {})]))[0]

    async def run(self, commands: list[tuple[str, tuple[Any, ...], Any]]) -> list[Any]:
        key = self.world.mp.store.queue_key()
        writes = [c for c in commands if c[1] and c[1][0] == key and c[0] != "expire"]
        if not writes:
            await asyncio.sleep(0)
            return [True] * len(commands)
        what = "Redis " + "+".join(c[0].upper() for c in writes)
        # redis-py may PING or connect before it sends, so a cancelled command has
        # either not been sent or has already run. Hence two steps.
        outcome = await self.world.outside(what, ("ok", "runs", REFUSED, LOST))
        if outcome == REFUSED:
            raise Injected
        replies = [self.apply(*c) if c in writes else True for c in commands]
        if outcome == "runs":
            outcome = await self.world.outside(f"{what} reply", ("ok", LOST))
        if outcome == LOST:
            raise Injected
        return replies

    def apply(self, name: str, args: tuple[Any, ...], _: Any) -> Any:
        if name == "rpush":
            self.queue.extend(args[1:])
        elif name == "lpush":
            for value in args[1:]:
                self.queue.insert(0, value)
        elif name == "lpop":
            return self.queue.pop(0) if self.queue else None
        elif name == "delete":
            self.queue.clear()
        elif name == "lrem":
            removed = 0
            while removed < args[1] and args[2] in self.queue:
                self.queue.remove(args[2])
                removed += 1
            return removed
        else:
            raise AssertionError(f"world.py does not know Redis {name} on the queue")
        return True


class _Pipe:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._commands: list[tuple[str, tuple[Any, ...], Any]] = []

    def __getattr__(self, name: str) -> Callable[..., _Pipe]:
        def queue(*a: Any, **k: Any) -> _Pipe:
            self._commands.append((name, a, k))
            return self

        return queue

    async def execute(self) -> list[Any]:
        return await self._redis.run(self._commands)


class Voice(discord.VoiceClient):
    """The voice client's play/stop contract: `after` is called once the player thread
    ends, which is the "song ends" event."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.song: Optional[YTDL] = None
        self.after: Any = None
        self.paused = False
        self.channel = SimpleNamespace(bitrate=128000)

    def play(self, source: Any, *, after: Any = None, **_: Any) -> None:
        if self.song is not None:
            raise discord.ClientException("Already playing audio.")
        source._frames_read = 500
        self.song, self.after, self.paused = source, after, False
        self.world.plays[label(source.queued)] += 1

    def ended(self) -> None:
        after, self.song, self.after = self.after, None, None
        after(None)

    def stop(self) -> None: ...

    def pause(self) -> None:
        self.paused = True

    def is_paused(self) -> bool:
        return self.paused

    def is_playing(self) -> bool:
        return self.song is not None and not self.paused

    def is_connected(self) -> bool:
        return True

    def __del__(self) -> None: ...


def label(item: QueueObject) -> str:
    return f"{item.title} (rest of it)" if item.is_resume else item.title


def song(name: str, *, lazy: bool = False, persisted: bool = True) -> QueueObject:
    """A queued song; a lazy one is still a search, as a Spotify playlist's tracks are."""
    return QueueObject(
        webpage_url="" if lazy else f"https://song/{name}",
        title=name,
        requester=_USER,
        user_input=f"https://song/{name}",
        duration=180,
        search=f"ytsearch:{name}" if lazy else "",
        persisted=persisted,
    )


_USER = SimpleNamespace(id=7, display_name="user", mention="@user")


class Player(musicplayer.MusicPlayer):
    """The real player. Only what talks to Discord's chat is replaced."""

    world: World

    async def _send_now_playing(self, song: YTDL) -> None:
        await self.world.outside("Discord posts the Now Playing card", ("ok",))

    async def _flush_played(self, items: Any) -> None:
        # Every way out of the queue other than playing reports its items here.
        for item in items:
            self.world.removed.add(label(item))

    async def _quiet(self, *_: Any, **__: Any) -> None: ...

    update_activity = send_with_np = _quiet
    _announce_resume = _announce_start_offset = _quiet
    _dispose_previous_np_card = _retire_np_host = _quiet
    _heartbeat_updater = _warm_stream = _quiet
    _drop_unplayable_stream_cache = _quiet


async def _lookup(what: str) -> str:
    try:
        return await WORLD.outside(what, ("ok", FAILS))
    except asyncio.CancelledError:
        # It may be cleaning up its own network work, so it ends later.
        await WORLD.outside(f"cancelled {what}", ("ends",))
        raise


async def _yt_stream(source: QueueObject, channel: Any, **_: Any) -> YTDL:
    outcome = await _lookup(f"stream lookup for {source.title}")
    if outcome == FAILS:
        WORLD.failed.add(label(source))
        raise Injected("video unavailable")
    data: Any = {
        "url": "u",
        "webpage_url": source.webpage_url,
        "title": source.title,
        "duration": 180,
    }
    return YTDL(channel, "u", data=data, queued=source)


async def _yt_source(requester: Any, search: str, **_: Any) -> QueueObject:
    name = search.removeprefix("ytsearch:")
    outcome = await _lookup(f"search for {name}")
    if outcome == FAILS:
        WORLD.failed.add(name)
        raise Injected("no result")
    return song(name)


def _counted(insert: Any) -> Any:
    """The real put or put_front, counting what it is given."""

    async def wrapper(self: Any, items: Any, **kwargs: Any) -> Any:
        WORLD.queued.update(label(i) for i in items)
        return await insert(self, items, **kwargs)

    return wrapper


# Finding 4: a removal chooses whether to settle the prefetch before it waits for the
# queue's mutex, so the queue it then holds can call for the settle it skipped.
REMOVAL_WAITED = "a removal waited for the queue's mutex"


def _judged(remove: Any) -> Any:
    """The real remove or remove_positions, noting a song it kept as starting while
    another song plays. Only the loop starts a song, inside the mutex hold the removal
    chose under, so a song playing here was already playing when it chose."""

    async def wrapper(self: Any, *args: Any) -> Any:
        # asyncio.Lock.acquire() waits while the lock is held or another task is
        # queued for it, which is the case for a moment after each release.
        lock = self._mutex
        waited = lock.locked() or any(not w.cancelled() for w in lock._waiters or ())
        outcome = await remove(self, *args)
        playing = WORLD.voice.song
        if (outcome.blocked or outcome.starting) and playing is not None:
            if outcome.starting:
                kept = [self._items[p - 1] for p in outcome.starting]
            else:
                needle, tier = args
                claims = list(self._items)[: self._cursor]
                kept = [item for item in claims if needle.tier_of(item) is tier]
            if waited:
                WORLD.triggers.add(REMOVAL_WAITED)
            names = ", ".join(label(item) for item in kept)
            WORLD.kept.append(
                f"{names} as starting while {label(playing.queued)} plays"
            )
        return outcome

    return wrapper


FROZE = "the bot froze: a coroutine spins and nothing else can run"


class Frozen(BaseException):
    """Breaks a spinning coroutine out of its loop; no handler in the bot catches it."""


def _froze(*_: Any) -> None:
    CRASHES.append(FROZE)
    raise Frozen


def install() -> None:
    """Point the real modules at the replacements above. Once per process."""
    queue = guild_queue.GuildQueue
    queue.put = _counted(queue.put)
    queue.put_front = _counted(queue.put_front)
    queue.remove = _judged(queue.remove)
    queue.remove_positions = _judged(queue.remove_positions)
    discord.FFmpegOpusAudio.__init__ = lambda *a, **k: None
    YTDL.cleanup = YTDL.__del__ = lambda *a: None
    YTDL.yt_stream = staticmethod(_yt_stream)
    YTDL.yt_source = staticmethod(_yt_source)
    musicplayer.time = SimpleNamespace(time=lambda: CLOCK, monotonic=lambda: CLOCK)
    # Any reorder will do, and one fixed reorder keeps every run the same.
    guild_queue.random = SimpleNamespace(shuffle=lambda xs: xs.reverse())
    for module in (guild_queue, musicplayer, redis_client, util):
        module.log = _Log()
    signal.signal(signal.SIGVTALRM, _froze)


WORLD: World


# ── The world ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class Waiting:
    name: str
    outcomes: tuple[str, ...]
    reply: asyncio.Future[str]


class World:
    def __init__(
        self,
        songs: list[QueueObject],
        commands: dict[str, Any],
        bad_songs: int,
        redis_faults: int,
    ) -> None:
        global WORLD
        WORLD = self
        self.loop = StepLoop()
        asyncio.events._set_running_loop(self.loop)
        self.tasks: list[asyncio.Task[Any]] = []
        self.loop.set_task_factory(self._track)
        self.loop.set_exception_handler(lambda _, c: CRASHES.append(str(c)))
        self.waiting: list[Waiting] = []
        self.closing = False
        self.allowance = {FAILS: bad_songs, REFUSED: redis_faults, LOST: redis_faults}
        self.plays: collections.Counter[str] = collections.Counter()
        self.triggers: set[str] = set()
        self.named: set[str] = set()
        self.removed: set[str] = set()
        self.kept: list[str] = []
        self.failed: set[str] = set()
        self.queued: collections.Counter[str] = collections.Counter()
        self.commands = commands  # still to be run
        self.running: dict[str, asyncio.Task[Any]] = {}
        self.place = asyncio.Lock()
        self.voice = Voice(self)
        self.redis = Redis(self)
        CRASHES.clear()
        settings = SimpleNamespace(
            idle_timeout_secs=lambda _: 1e9, np_refresh_secs=lambda _: 1e9
        )
        channel = SimpleNamespace(send=self._send, id=3)
        guild = SimpleNamespace(
            id=1,
            me=None,
            owner=None,
            voice_client=self.voice,
            get_member=lambda _: None,
        )
        bot = SimpleNamespace(
            loop=self.loop,
            wait_until_ready=self._send,
            is_closed=lambda: False,
            get_user=lambda _: None,
            history_drainer=None,
        )
        cog = SimpleNamespace(
            guild_settings=settings,
            debug_settings=SimpleNamespace(decorate=lambda *a, **k: None),
        )
        self.mp = Player(bot, guild, channel, cog, redis=self.redis)
        self.mp.world = self
        self.queue = self.mp.queue
        for item in songs:
            self.queue._items.append(item)
            self.queued[label(item)] += 1
            if item.persisted:
                self.redis.queue.append(guild_queue._to_entry(item).to_redis())
        self.queue._sync_wake()
        self.mp._restore_complete.set()
        self.mp._playback_gate.set()
        self.mp._player = self.loop.create_task(self.mp.loop())
        self.settle()

    async def _send(self, *_: Any, **__: Any) -> None: ...

    def _track(self, loop: Any, coro: Any, **kw: Any) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.Task(coro, loop=loop, **kw)
        self.tasks.append(task)
        return task

    def new(self, name: str) -> QueueObject:
        """A song a command is about to queue, named apart from any before it."""
        while name in self.named:
            name += "'"
        self.named.add(name)
        return song(name)

    async def outside(self, name: str, outcomes: tuple[str, ...]) -> str:
        if self.closing:
            raise Injected
        entry = Waiting(name, outcomes, self.loop.create_future())
        self.waiting.append(entry)
        try:
            return await entry.reply
        finally:
            self.waiting.remove(entry)

    # ── Events ───────────────────────────────────────────────────────────────────

    def events(self) -> list[str]:
        """Everything that could happen next, in words."""
        found = []
        for i, w in enumerate(self.waiting):
            if w.reply.done():
                continue
            # A second identical wait gets a number, so each event names one wait.
            twin = sum(1 for o in self.waiting[:i] if o.name == w.name)
            name = f"{w.name} #{twin + 1}" if twin else w.name
            found.extend(f"{name}: {o}" for o in w.outcomes if self.allowance.get(o, 1))
        if self.voice.song is not None:
            found.append(f"{label(self.voice.song.queued)} ends")
        found.extend(f"user runs {c}" for c in self.commands)
        return found

    def fire(self, event: str) -> None:
        if event.startswith("user runs "):
            name = event.removeprefix("user runs ")
            command = self.commands.pop(name)
            self.running[name] = self.loop.create_task(command(self))
            return
        if self.voice.song is not None and event.endswith(" ends"):
            self.voice.ended()
            return
        name, _, outcome = event.rpartition(": ")
        base, _, twin = name.partition(" #")
        same = [w for w in self.waiting if w.name == base]
        same[int(twin) - 1 if twin else 0].reply.set_result(outcome)
        if outcome == FAILS:
            self.allowance[FAILS] -= 1
        elif outcome in (REFUSED, LOST):
            self.allowance[REFUSED] = self.allowance[LOST] = self.allowance[LOST] - 1

    def ticks(self, count: int) -> bool:
        """Run `count` scheduler passes; False when the bot came to rest first."""
        signal.setitimer(signal.ITIMER_VIRTUAL, 2)  # seconds of CPU; a pass takes µs
        try:
            while count and self.loop._ready:
                self.loop._run_once()
                count -= 1
        finally:
            signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        return bool(self.loop._ready)

    def settle(self) -> None:
        """Run the bot until only outside events can move it."""
        if self.ticks(2000):
            CRASHES.append(FROZE)

    def close(self) -> None:
        """Run every coroutine to its end, so none is left for the garbage collector
        to finish inside a later world."""
        self.closing = True
        while live := [t for t in self.tasks if not t.done()]:
            for task in live:
                task.cancel()
            self.ticks(50)
        for task in self.tasks:
            if not task.cancelled():
                task.exception()  # read, so asyncio does not report it as dropped
        self.loop.close()
        asyncio.events._set_running_loop(None)

    # ── Reading the state ────────────────────────────────────────────────────────

    def memory(self) -> list[str]:
        return [label(i) for i in self.queue._items]

    def on_redis(self) -> list[str]:
        found = []
        for blob in self.redis.queue:
            entry = json.loads(blob)
            name = entry.get("title") or entry.get("ytsearch", "")
            found.append(f"{name} (rest of it)" if entry.get("is_resume") else name)
        return found

    def digest(self) -> bytes:
        return hashlib.blake2b(repr(self.state()).encode(), digest_size=16).digest()

    def state(self) -> tuple[Any, ...]:
        """Everything that decides what the bot does next: the queue, the player, every
        suspended coroutine with its local variables, and what the outside world still
        owes. Two worlds with equal states behave the same from here on."""
        seen: dict[int, int] = {}
        live = [t for t in self.tasks if not t.done()]
        waits = {id(getattr(t, "_fut_waiter", None)): n for n, t in enumerate(live)}
        locks = [
            (lock.locked(), [waits.get(id(f)) for f in lock._waiters or ()])
            for lock in (self.queue._mutex, self.place)
        ]
        return (
            _fields(self.queue, seen),
            _fields(self.mp, seen),
            locks,
            self.redis.queue,
            [_stack(t.get_coro(), seen) for t in live],
            [(w.name, w.reply.done()) for w in self.waiting],
            sorted(self.allowance.items()),
            sorted(self.commands),
            sorted(self.plays.items()),
            sorted(self.triggers),
            sorted(self.removed),
            self.kept,
            sorted(self.failed),
            sorted(self.queued.items()),
            None if self.voice.song is None else label(self.voice.song.queued),
            self.voice.paused,
        )


def _fields(obj: Any, seen: dict[int, int]) -> Any:
    return [
        (name, _canon(getattr(obj, name), seen))
        for cls in type(obj).__mro__
        for name in cls.__dict__.get("__slots__", ())
        if hasattr(obj, name)
    ]


def _canon(value: Any, seen: dict[int, int], depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, str, bytes, float)):
        return value
    if isinstance(value, (QueueObject, YTDL, asyncio.Task)):
        # Identity matters to the bot (`task is not self._prefetch_task`), so an object
        # is named by the order it is met in, and described the first time.
        if id(value) in seen:
            return ("same as", seen[id(value)])
        seen[id(value)] = len(seen)
        if isinstance(value, asyncio.Task):
            if not value.done():
                return ("running", value.get_coro().__qualname__)
            if value.cancelled():
                return "cancelled"
            if value.exception() is not None:
                return ("raised", type(value.exception()).__name__)
            return ("finished", _canon(value.result(), seen, depth + 1))
        if isinstance(value, YTDL):
            return ("stream", _canon(value.queued, seen, depth + 1))
        return ("queued", label(value), value.persisted, value.search, value.ts)
    if isinstance(value, asyncio.Event):
        return value.is_set()
    if isinstance(value, (list, tuple, collections.deque)) and depth < 4:
        return [_canon(v, seen, depth + 1) for v in value]
    if isinstance(value, dict) and depth < 4:
        return [
            (_canon(k, seen, depth + 1), _canon(v, seen, depth + 1))
            for k, v in value.items()
        ]
    return type(value).__name__


def _stack(coro: Any, seen: dict[int, int]) -> Any:
    frames = []
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "ag_frame", None)
        if frame is None:
            break
        local: Any = None
        if frame.f_code.co_filename.startswith(OURS):
            local = [
                (k, _canon(v, seen)) for k, v in frame.f_locals.items() if k != "self"
            ]
        frames.append((frame.f_code.co_qualname, frame.f_lasti, local))
        coro = getattr(coro, "cr_await", None) or getattr(coro, "ag_await", None)
    return frames
