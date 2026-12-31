"""One guild, running the bot's real playback loop and queue on a hand-stepped
event loop.

Real code under check: GuildQueue, GuildRedisStore's queue and parked-song writes and
its restore read, and MusicPlayer's loop, prefetch, interject, queue_* methods, start()
and _restore_state(). Everything outside the process is an event the search in check.py
fires: a Redis reply, a stream lookup finishing, a song ending, a user running a
command, the process dying. asyncio runs ready callbacks in one fixed order, so the
order of those events is the only freedom the real bot has.
"""

# Objects here stand in for parts of discord.py and asyncio, which pyright cannot see.
# pyright: reportArgumentType=false, reportAssignmentType=false
# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false

import asyncio
import collections
import contextlib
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
import src.guild_state as guild_state
import src.musicplayer as musicplayer
import src.redis_client as redis_client
import src.util as util
from src.queue_item import QueueObject
from src.youtube import YTDL

GUILD = 1
_KEYS = redis_client.GuildRedisStore(None, GUILD)
QUEUE_KEY, STATE_KEY = _KEYS.queue_key(), _KEYS.state_key()
PARKED = guild_state.StateField.CURRENT_SONG.encode()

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
    """The two keys a restart reads back: the queue list, and the state hash that parks
    the playing song. A new command on either raises, so this file cannot fall behind
    the store silently. Commands on other keys succeed and store nothing.

    A command that writes the queue waits for the search, with everything else in its
    pipeline, so the start transaction parks a song in the step its LPOP lands. Any
    other command lands at once."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.queue: list[bytes] = []
        self.state: dict[bytes, bytes] = {}

    def pipeline(self, transaction: bool = True) -> _Pipe:
        return _Pipe(self)

    async def lpop(self, *a: Any) -> Any:
        return (await self.run([("lpop", a, {})]))[0]

    async def delete(self, *a: Any) -> Any:
        return (await self.run([("delete", a, {})]))[0]

    async def run(self, commands: list[tuple[str, tuple[Any, ...], Any]]) -> list[Any]:
        writes = [c for c in commands if _writes_queue(c)]
        if not writes:
            await asyncio.sleep(0)
            return [self.apply(*c) for c in commands]
        what = "Redis " + "+".join(c[0].upper() for c in writes)
        # redis-py may PING or connect before it sends, so a cancelled command has
        # either not been sent or has already run. Hence two steps.
        outcome = await self.world.outside(what, ("ok", "runs", REFUSED, LOST))
        if outcome == REFUSED:
            for name, args, kwargs in commands:
                parks = (kwargs.get("mapping") or {}).get(PARKED.decode())
                if name == "hset" and args[0] == STATE_KEY and parks:
                    self.world.unparked.add(_entry_label(parks.encode()))
            raise Injected
        replies = [self.apply(*c) for c in commands]
        if outcome == "runs":
            outcome = await self.world.outside(f"{what} reply", ("ok", LOST))
        if outcome == LOST:
            raise Injected
        return replies

    def apply(self, name: str, args: tuple[Any, ...], kwargs: Any) -> Any:
        key = args[0] if args else None
        if key == QUEUE_KEY:
            return self._on_queue(name, args)
        if key == STATE_KEY:
            return self._on_state(name, args, kwargs)
        return {"hgetall": {}, "lrange": [], "llen": 0}.get(name, True)

    def _on_queue(self, name: str, args: tuple[Any, ...]) -> Any:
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
        elif name == "lrange":
            return list(self.queue)
        elif name == "llen":
            return len(self.queue)
        elif name != "expire":
            raise AssertionError(f"world.py does not know Redis {name} on the queue")
        return True

    def _on_state(self, name: str, args: tuple[Any, ...], kwargs: Any) -> Any:
        if name == "hset":
            pairs = dict(kwargs.get("mapping") or {})
            if len(args) == 3:
                pairs[args[1]] = args[2]
            for field, value in pairs.items():
                self.state[str(field).encode()] = str(value).encode()
            if PARKED.decode() in map(str, pairs):
                self.world.started = True
        elif name == "hdel":
            for field in args[1:]:
                self.state.pop(str(field).encode(), None)
        elif name == "hgetall":
            return dict(self.state)
        elif name != "expire":
            raise AssertionError(f"world.py does not know Redis {name} on the state")
        return True

    def listed(self) -> list[str]:
        """The queue list, by song."""
        return [_entry_label(blob) for blob in self.queue]

    def parked(self) -> Optional[str]:
        """The song the state hash parks, which a restart re-queues first."""
        blob = self.state.get(PARKED)
        return _entry_label(blob) if blob else None


def _writes_queue(command: tuple[str, tuple[Any, ...], Any]) -> bool:
    name, args, _ = command
    return (
        bool(args) and args[0] == QUEUE_KEY and name not in ("expire", "lrange", "llen")
    )


def _entry_label(blob: bytes) -> str:
    entry = json.loads(blob)
    name = entry.get("title") or entry.get("ytsearch", "")
    return f"{name} (rest of it)" if entry.get("is_resume") else name


class _Pipe:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self.command_stack: list[tuple[str, tuple[Any, ...], Any]] = []

    def __getattr__(self, name: str) -> Callable[..., _Pipe]:
        def queue(*a: Any, **k: Any) -> _Pipe:
            self.command_stack.append((name, a, k))
            return self

        return queue

    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        return await self._redis.run(self.command_stack)


class Voice(discord.VoiceClient):
    """The voice client's play/stop contract: `after` is called once the player thread
    ends, which is the "song ends" event. A stopped song is silent until then."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.song: Optional[YTDL] = None
        self.after: Any = None
        self.paused = False
        self.stopped = False
        self.channel = SimpleNamespace(bitrate=128000)

    def play(self, source: Any, *, after: Any = None, **_: Any) -> None:
        if self.song is not None:
            raise discord.ClientException("Already playing audio.")
        source._frames_read = 500
        self.song, self.after, self.paused = source, after, False
        self.stopped = False
        self.world.plays[label(source.queued)] += 1
        self.world.waited = False
        self.world.started = False

    def ended(self) -> None:
        after, self.song, self.after = self.after, None, None
        after(None)

    def stop(self) -> None:
        self.stopped = True

    def audible(self) -> Optional[YTDL]:
        return None if self.stopped else self.song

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

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.play_next = _SongWait()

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

    async def _restore_state(self) -> None:
        await super()._restore_state()
        self.world.restored()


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
    """The real put or put_front, counting what it is given and, until it returns,
    what it is still inserting."""

    async def wrapper(self: Any, items: Any, **kwargs: Any) -> Any:
        names = [label(i) for i in items]
        WORLD.queued.update(names)
        WORLD.inserting.update(names)
        try:
            return await insert(self, items, **kwargs)
        finally:
            WORLD.inserting.subtract(names)

    return wrapper


def _judged(remove: Any) -> Any:
    """The real remove or remove_positions, noting a song it kept as starting while
    another song plays. Only the loop starts a song, inside the mutex hold the removal
    chose under, so a song playing here was already playing when it chose."""

    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        outcome = await remove(self, *args, **kwargs)
        playing = WORLD.voice.song
        if (outcome.blocked or outcome.starting) and playing is not None:
            if outcome.starting:
                kept = [self._items[p - 1] for p in outcome.starting]
            else:
                needle, tier = args
                claims = list(self._items)[: self._cursor]
                kept = [item for item in claims if needle.tier_of(item) is tier]
            names = ", ".join(label(item) for item in kept)
            WORLD.kept.append(
                f"{names} as starting while {label(playing.queued)} plays"
            )
        return outcome

    return wrapper


# Finding 5: a song that stops before the loop reaches play_next.wait() stays parked
# until the loop gets there, so a restart in between plays it again.
STALE_PARK = "the process died while Redis parked a song it owed no rest of"

# Finding 6: a song a command stops stays parked until its `after` callback runs and
# the loop deletes the park, so a restart in between plays it again.
STOPPED_PARK = "the process died while Redis parked a song stopped before its end ran"


class _SongWait(asyncio.Event):
    """play_next, recording that the loop is waiting out the song it started."""

    async def wait(self) -> bool:
        WORLD.waited = True
        return await super().wait()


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
    for module in (guild_queue, guild_state, musicplayer, redis_client, util):
        module.log = _Log()
    signal.signal(signal.SIGVTALRM, _froze)


WORLD: World


# ── The world ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class Waiting:
    name: str
    outcomes: tuple[str, ...]
    reply: asyncio.Future[str]


CRASH = "the bot process dies"


class World:
    def __init__(
        self,
        songs: list[QueueObject],
        commands: dict[str, Any],
        bad_songs: int,
        redis_faults: int,
        crashes: int = 0,
    ) -> None:
        global WORLD
        WORLD = self
        self.loop = StepLoop()
        asyncio.events._set_running_loop(self.loop)
        self.tasks: list[asyncio.Task[Any]] = []
        self.born = 0  # where the running process's tasks start in self.tasks
        self.loop.set_task_factory(self._track)
        self.loop.set_exception_handler(lambda _, c: CRASHES.append(str(c)))
        self.waiting: list[Waiting] = []
        self.closing = False
        self.allowance = {
            FAILS: bad_songs,
            REFUSED: redis_faults,
            LOST: redis_faults,
            CRASH: crashes,
        }
        self.plays: collections.Counter[str] = collections.Counter()
        self.triggers: set[str] = set()
        self.named: set[str] = set()
        self.removed: set[str] = set()
        self.kept: list[str] = []
        self.failed: set[str] = set()
        self.queued: collections.Counter[str] = collections.Counter()
        self.inserting: collections.Counter[str] = collections.Counter()
        self.unparked: set[str] = set()  # songs whose refused start parked nothing
        self.waited = False  # the loop has reached play_next.wait() for the last play
        self.started = False  # the last play's start transaction has parked it
        self.expected: list[str] = []
        self.misrestored: Optional[str] = None
        self.commands = commands  # still to be run
        self.running: dict[str, asyncio.Task[Any]] = {}
        self.redis = Redis(self)
        CRASHES.clear()
        settings = SimpleNamespace(
            idle_timeout_secs=lambda _: 1e9,
            np_refresh_secs=lambda _: 1e9,
            # The restore's settings leg: nothing cached, nothing stored.
            peek=lambda _: None,
            reading=contextlib.nullcontext,
            seed=lambda *a, **k: frozenset(),
        )
        self.channel = SimpleNamespace(send=self._send, id=3)
        self.guild = SimpleNamespace(
            id=GUILD,
            me=None,
            owner=None,
            voice_client=None,
            get_member={_USER.id: _USER}.get,
        )
        self.bot = SimpleNamespace(
            loop=self.loop,
            wait_until_ready=self._send,
            is_closed=lambda: False,
            get_user=lambda _: None,
            history_drainer=None,
        )
        self.cog = SimpleNamespace(
            guild_settings=settings,
            debug_settings=SimpleNamespace(decorate=lambda *a, **k: None),
        )
        self._boot()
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

    def _boot(self) -> None:
        """A process's own voice connection, place lock and player."""
        self.voice = Voice(self)
        self.guild.voice_client = self.voice
        self.place = asyncio.Lock()
        self.mp = Player(self.bot, self.guild, self.channel, self.cog, redis=self.redis)
        self.mp.world = self
        self.queue = self.mp.queue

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
        waiting = self.waiting  # a crash replaces the list, not this entry's
        waiting.append(entry)
        try:
            return await entry.reply
        finally:
            waiting.remove(entry)

    # ── The process dying ────────────────────────────────────────────────────────

    def crash(self) -> None:
        """SIGKILL, as a deploy sends it: no handler runs. The process's memory is
        gone and its coroutines never run again; a command it had sent applied if
        its reply was what it still waited for. Redis keeps what it holds. A new
        process connects to voice and starts its player, as restore_guild does."""
        self._owed_across_the_crash()
        self.allowance[CRASH] -= 1
        self.waited = self.started = False
        self.born = len(self.tasks)
        self.waiting = []
        self.inserting.clear()
        parked = self.redis.parked()
        self.expected = ([parked] if parked else []) + self.redis.listed()
        self._boot()
        self.mp.start()

    def _owed_across_the_crash(self) -> None:
        """Carry the count of what is owed over the crash. The song it cut off owes
        its rest, unless an interjection's tail for it is saved already; a song whose
        start transaction had not landed is still queued, so it owes a replay even
        if it has ended. A command still running had not replied, so it promised
        nothing: a song it was putting is owed only as far as Redis kept a copy, and
        one it was taking out stays out if Redis lost it. A song a restart re-queued
        from the parked slot is in memory only until it starts, and is not owed again
        (at-most-once). A flagged mirror is one the bot knew was wrong after a failed
        write, so what Redis holds is what is owed."""
        listed = self.redis.listed()
        parked = self.redis.parked()
        saved = collections.Counter([*listed, *([parked] if parked else [])])
        if self.queue.mirror_dirty:
            for name in {*self.queued, *saved}:
                self.queued[name] = self.plays[name] + saved[name]
            self.removed -= set(saved)
            return
        again = self.voice.audible()
        if again is not None and f"{again.queued.title} (rest of it)" in listed:
            again = None
        starting = self.mp.current_song if self.mp._song_started else None
        if starting is not None and self.started:
            # Its start landed, so an entry with its label is an interjection's
            # tail, owed on its own.
            starting = None
        if again is None and starting is not None and label(starting.queued) in listed:
            again = starting
        if again is not None and not saved[label(again.queued)]:
            # Its start transaction was refused, so nothing saved it: no recovery.
            assert label(again.queued) in self.unparked
            again = None
        if again is not None:
            self.queued[label(again.queued)] += 1
        stale = parked is not None and (again is None or label(again.queued) != parked)
        if stale and not self.waited:
            self.triggers.add(STALE_PARK)
        stopped = self.voice.song if self.voice.stopped else None
        if stale and stopped is not None and label(stopped.queued) == parked:
            self.triggers.add(STOPPED_PARK)
        unsaved = {*+self.inserting}
        unsaved |= {label(i) for i in self.queue._items if not i.persisted}
        for name in unsaved:
            self.queued[name] = min(self.queued[name], self.plays[name] + saved[name])
        mine = self.tasks[self.born :]
        busy = [n for n, t in self.running.items() if not t.done() and t in mine]
        if any(n.startswith(("-remove", "-clear", "-jump")) for n in busy):
            memory = set(self.memory())
            for name, count in self.queued.items():
                if count > self.plays[name] and not saved[name] and name not in memory:
                    self.removed.add(name)

    def restored(self) -> None:
        """The new process's restore just returned."""
        if self.memory() != self.expected:
            self.misrestored = (
                f"Redis held {self.expected} and the restart queued {self.memory()}"
            )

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
            found.append(self._song_ends())
        found.extend(f"user runs {c}" for c in self.commands)
        if self.allowance[CRASH]:
            found.append(CRASH)
        return found

    def _song_ends(self) -> str:
        assert self.voice.song is not None
        return f"{label(self.voice.song.queued)} ends"

    def fire(self, event: str) -> None:
        if event == CRASH:
            self.crash()
            return
        if event.startswith("user runs "):
            name = event.removeprefix("user runs ")
            command = self.commands.pop(name)
            self.running[name] = self.loop.create_task(command(self))
            return
        if self.voice.song is not None and event == self._song_ends():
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
        """Run every coroutine to its end, a dead process's too, so none is left for
        the garbage collector to finish inside a later world."""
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
        return self.redis.listed()

    def digest(self) -> bytes:
        return hashlib.blake2b(repr(self.state()).encode(), digest_size=16).digest()

    def state(self) -> tuple[Any, ...]:
        """Everything that decides what the bot does next: the queue, the player, every
        suspended coroutine with its local variables, and what the outside world still
        owes. Two worlds with equal states behave the same from here on."""
        seen: dict[int, int] = {}
        live = [t for t in self.tasks[self.born :] if not t.done()]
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
            self.misrestored,
            # Read only when the process dies, so ignored once it no longer can.
            self.allowance[CRASH]
            and (
                self.redis.parked(),
                self.voice.stopped,
                sorted((+self.inserting).items()),
                sorted(self.unparked),
                self.waited,
                self.started,
            ),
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
