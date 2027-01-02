"""One guild, running the bot's real queue, playback loop and session commands on a
hand-stepped event loop.

Real code under check: GuildQueue, GuildRedisStore's queue, parked-song and recovery-lock
writes and its restore read, MusicPlayer's loop, prefetch, interject, queue_* methods,
start() and _restore_state(), MusicBot.get_mp(), cleanup() and its command hooks,
PlayRegistry, VoiceWatchdog, restore_guild() and the bodies of the commands check.py
runs by name. Everything outside the process is an event the search in check.py fires: a
Redis reply, a lookup finishing, a song ending, a user running a command, voice dropping,
time passing, the process dying. asyncio runs ready callbacks in one fixed order, so the
order of those events is the only freedom the real bot has.
"""

# Objects here stand in for parts of discord.py and asyncio, which pyright cannot see.
# pyright: reportArgumentType=false, reportAssignmentType=false
# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false

import asyncio
import collections
import contextlib
import dataclasses
import datetime
import enum
import hashlib
import json
import os
import re
import signal
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Optional

import discord
from discord.ext import commands as dpy

import src.commands.join as join_command
import src.commands.play as play_command
import src.guild_queue as guild_queue
import src.guild_state as guild_state
import src.musicbot as musicbot
import src.musicplayer as musicplayer
import src.play_placement as play_placement
import src.recovery as recovery
import src.redis_client as redis_client
from src.queue_item import QueueObject
from src.youtube import YTDL

GUILD = 1
_KEYS = redis_client.GuildRedisStore(None, GUILD)
QUEUE_KEY, STATE_KEY = _KEYS.queue_key(), _KEYS.state_key()
HISTORY_KEY, LOCK_KEY = _KEYS.history_key(), _KEYS._recovery_lock_key()
PARKED = guild_state.StateField.CURRENT_SONG.encode()
CHANNEL = guild_state.StateField.VOICE_CHANNEL_ID.encode()

# Code whose local variables are part of a state: the bot's, and this directory's.
SRC = os.path.dirname(os.path.abspath(musicplayer.__file__))
OURS = (SRC, os.path.dirname(os.path.abspath(__file__)))
CLOCK = 1_000_000.0
ALONE_SECS = 1.0  # the alone-disconnect setting; the countdown renders every second


# ── Replacements for what sits outside the bot's process ─────────────────────────


class _NoIO:
    def select(self, timeout: Any = None) -> list[Any]:
        return []

    def close(self) -> None: ...


class StepLoop(asyncio.BaseEventLoop):
    """asyncio's own scheduler with no sockets and no threads. Its clock stands still
    until the search fires "N s pass", which moves it to the next timer."""

    def __init__(self) -> None:
        super().__init__()
        self._selector = _NoIO()
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def timers(self) -> list[float]:
        """Seconds until each timer fires, soonest first."""
        due = (t._when - self.now for t in self._scheduled if not t.cancelled())
        return sorted(round(secs, 3) for secs in due)

    def _process_events(self, event_list: Any) -> None: ...

    def _write_to_self(self) -> None: ...

    def run_in_executor(self, executor: Any, func: Any, *args: Any) -> Any:
        done = self.create_future()
        done.set_result(func(*args))
        return done


class Injected(Exception):
    """A failure the search chose: a Redis command or a lookup that did not work."""


class VoiceRefused(Injected, discord.ClientException):
    """What discord.py raises for a play or a connect the connection cannot take."""


class JoinTimedOut(Injected, TimeoutError):
    """A voice handshake that never completed."""


# Outcomes that use up a scenario's allowance, and which allowance.
REFUSED, LOST, FAILS = "refused", "reply lost", "fails"
BLIND, DEAD, NO_JOIN = "the read fails", "stream is refused", "times out"
ERROR = "raises"
CRASH = "the bot process dies"
TIME = "pass"
DROP = "voice drops"
EJECT = "someone disconnects the bot"
LEAVE = "everyone leaves the voice channel"
RETURN = "someone comes back to the voice channel"
RECONNECT = "voice comes back"
GONE = "voice is lost"
DELETES = "Redis deletes the playing record"
READS = "the restart reads the saved queue"

# What the bot does wrong today, by cause. check.py names the finding for each.
SILENT = "a song that failed to prepare left without a message"
SHIFTED = "an error in the loop left the claim of the song it had ready"
EATEN = "a restart that could not read the saved queue"
DEAF = "a teardown's cancel was swallowed while the next song loaded"
VOICELESS = "a song's turn came while voice was down"
OUTLIVED = "a join was replaced or stopped, and nothing cancelled it"
TWO_PLAYERS = "a command built a player while a restart was joining voice"
STALE_PARK = "the process died while Redis parked a song it owed no rest of"
UNSAVED_HEAD = "a teardown took a cut-off song that was only in memory"
CLEARED_RETRY = "-clear ran while a refused song was in no list"
UNSAVED_RETRY = "the process died before it saved the retry of a refused song"
UNREADY = "the next song changed, or failed to load, after the one try at loading it"
INSERT_CUT_OFF = "a stalled insert was cut off before it could start the preload"
LEFTOVER = "a loaded song's queue entry went and its ffmpeg did not"
OVERLAP = (
    "a command built a player while the last session still ended or wrote its queue"
)
RETIRE_CUT_OFF = "a command cancelled the preload of a song's rest as it failed"
ROW_CUT_OFF = "a teardown began while the song's row was being written"
LOCKED = "a restart found the lock of a process that died restoring"
UNANSWERED = "a session ended while the -play that began it looked its song up"
EARLY_REST = "-play --now parked a song's rest before the song had started"
CUT_SHORT = "a stalled -play --now was cut short inside its insert"
UNSTARTED = "a teardown took the loop with a song opened and not yet playing"
ERROR_ROW = "an error in the loop as a song ended"
STOP_ROW = "a song began while a teardown waited for a -play to finish inserting"
FLUSHED_TWICE = (
    "a song -clear took as it loaded then failed, was kept, or was torn down"
)
EARLY_ROW = "the bot stopped with the row of a song's rest written and the rest saved"
AUTHOR_LEFT = "the author left voice before their command joined it"
EMPTY_ROOM = "the bot joined a channel everyone had left"


class _Log:
    """Swallows log lines, and keeps any exception logged that the search did not
    inject. The bot logs most exceptions and carries on, so without this a crash in
    the bot, or a hole in this file, would pass for a song that failed to load."""

    def _line(self, *_: Any, **__: Any) -> None:
        error = sys.exception()
        if error is None or isinstance(error, _EXPECTED):
            return
        if isinstance(error, AssertionError):
            file = _raised_in(error)
            if file == musicplayer.__file__ and WORLD.guild.voice_client is None:
                WORLD.refused_by_voice()  # the loop's own "voice is connected" assert
                return
            if file == join_command.__file__ and _USER.voice is None:
                WORLD.blame(AUTHOR_LEFT)
                return
        if isinstance(error, TimeoutError) and WORLD.loop.now:
            return  # one of the bot's own bounds, which the search ran out
        CRASHES.append(f"{type(error).__name__}: {error}")

    info = debug = warning = error = exception = _line


def _raised_in(error: BaseException) -> str:
    """The file that raised it."""
    tb = error.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    return tb.tb_frame.f_code.co_filename if tb is not None else ""


# A failure the search injected, a cancel, and the reply to a song that will not play.
_EXPECTED = (
    Injected,
    asyncio.CancelledError,
    play_command.InterjectionFailed,
    play_placement.PlaceStalled,
)
CRASHES: list[str] = []


class Redis:
    """The keys a restart reads back: the queue list, the state hash that parks the
    playing song and names the voice channel, and the history list. A new command on the
    first two raises, so this file cannot fall behind the store silently. Commands on
    other keys succeed and store nothing.

    A command that writes the queue waits for the search, with everything else in its
    pipeline, so the start transaction parks a song in the step its LPOP lands. Any
    other command lands at once."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.queue: list[bytes] = []
        self.state: dict[bytes, bytes] = {}
        self.history: list[bytes] = []
        self.lock: Optional[bytes] = None  # the restart's lock on the guild

    def pipeline(self, transaction: bool = True) -> _Pipe:
        return _Pipe(self)

    async def lpop(self, *a: Any) -> Any:
        return (await self.run([("lpop", a, {})]))[0]

    async def delete(self, *a: Any) -> Any:
        return (await self.run([("delete", a, {})]))[0]

    async def hmget(self, *a: Any) -> Any:
        return (await self.run([("hmget", a, {})]))[0]

    async def set(self, key: str, value: str, **_: Any) -> Any:
        assert key == LOCK_KEY, f"world.py does not know Redis set on {key}"
        if self.lock is not None:
            if self.world.died_restoring:
                self.world.blame(LOCKED)
            return None
        self.lock = value.encode()
        return True

    async def get(self, key: str) -> Any:
        return self.lock if key == LOCK_KEY else None

    async def run(self, commands: list[tuple[str, tuple[Any, ...], Any]]) -> list[Any]:
        writes = [c for c in commands if _writes_queue(c)]
        if not writes:
            if any(c[0] == "lrange" and c[1][0] == QUEUE_KEY for c in commands):
                await self._read_back()
            else:
                await asyncio.sleep(0)
            deletes = any(
                c[0] == "hdel" and PARKED.decode() in map(str, c[1]) for c in commands
            )
            if deletes and self.parked() and self.world.slow:
                await self.world.outside(DELETES, ("ok",))
            records = any(c[0] == "lpush" and c[1][0] == HISTORY_KEY for c in commands)
            if records and self.world.slow:
                await self.world.outside("Redis writes the history row", ("ok",))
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
        if any((k.get("mapping") or {}).get(PARKED.decode()) for _, _, k in commands):
            voice = self.world.voice
            self.world.parked_late = voice is not None and voice.stopped
        if outcome == "runs":
            outcome = await self.world.outside(f"{what} reply", ("ok", LOST))
        if outcome == LOST:
            raise Injected
        if any((k.get("mapping") or {}).get(PARKED.decode()) for _, _, k in commands):
            self.world.start_known = True
        return replies

    async def _read_back(self) -> None:
        """The restore's read of the saved queue."""
        world = self.world
        waits = world.allowance[BLIND] or world.session
        outcome = await world.outside(READS, ("ok", BLIND)) if waits else "ok"
        saved = ([p] if (p := self.parked()) else []) + self.listed()
        if outcome == BLIND:
            world.unread = collections.Counter(saved)
            world.played_then = world.plays.copy()
            world.queued_then = world.queued.copy()
            world.gone_then = world.gone.copy()
            world.blinded = True
            raise Injected
        await asyncio.sleep(0)
        world.expected = saved

    def apply(self, name: str, args: tuple[Any, ...], kwargs: Any) -> Any:
        key = args[0] if args else None
        if key == QUEUE_KEY:
            return self._on_queue(name, args)
        if key == STATE_KEY:
            return self._on_state(name, args, kwargs)
        if key == LOCK_KEY and name == "delete":
            self.lock = None
        if key == HISTORY_KEY and name == "lpush":
            self.history[:0] = args[1:]
        if key == HISTORY_KEY and name == "lrange":
            return list(self.history)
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
        elif name == "hmget":
            return [self.state.get(str(field).encode()) for field in args[1:]]
        elif name != "expire":
            raise AssertionError(f"world.py does not know Redis {name} on the state")
        return True

    def listed(self) -> list[str]:
        """The queue list, by song."""
        return [_entry_label(blob) for blob in self.queue]

    def rests(self) -> list[tuple[tuple[float, str], str]]:
        """The songs in the queue list that are the rest of a play: which, and its title."""
        saved = [json.loads(blob) for blob in self.queue]
        return [
            ((e["played_at"], e["webpage_url"]), e["title"])
            for e in saved
            if e.get("played_at")
        ]

    def parked(self) -> Optional[str]:
        """The song the state hash parks, which a restart re-queues first."""
        blob = self.state.get(PARKED)
        return _entry_label(blob) if blob else None

    def replayable(self) -> list[tuple[float, str]]:
        """The history rows, by what -replay reads off one."""
        rows = [json.loads(blob) for blob in self.history]
        return [(row["played_at"], row["webpage_url"]) for row in rows]

    def plays_owed(self) -> set[tuple[float, str]]:
        """The plays whose rest is saved, as `World.rows` names a play."""
        blobs = [*self.queue, *filter(None, [self.state.get(PARKED)])]
        entries = [json.loads(blob) for blob in blobs]
        return {(e.get("played_at", 0.0), e["webpage_url"]) for e in entries}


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
        self._watching = False
        self.command_stack: list[tuple[str, tuple[Any, ...], Any]] = []

    def __getattr__(self, name: str) -> Callable[..., _Pipe]:
        def queue(*a: Any, **k: Any) -> _Pipe:
            self.command_stack.append((name, a, k))
            return self

        return queue

    async def __aenter__(self) -> _Pipe:
        return self

    async def __aexit__(self, *_: Any) -> None: ...

    async def watch(self, *_: Any) -> None:
        self._watching = True

    async def unwatch(self) -> None:
        self._watching = False

    def multi(self) -> None:
        self._watching = False

    def get(self, key: str) -> Any:
        assert self._watching, "world.py knows a pipelined GET only under WATCH"
        return self._redis.get(key)

    async def execute(self, raise_on_error: bool = True) -> list[Any]:
        return await self._redis.run(self.command_stack)


# ── Discord ──────────────────────────────────────────────────────────────────────


class Voice(discord.VoiceClient):
    """The voice client's contract: `after` is called once the player thread ends,
    which is the "song ends" event. A stopped song is silent until then, and a dropped
    connection holds its song until voice comes back or is lost."""

    def __init__(self, world: World, channel: Room, *, connected: bool = True) -> None:
        self.world = world
        self.channel = channel
        self.connected = self.worked = connected
        self.torn_down = False  # a teardown, not a command, ended it
        self.song: Optional[YTDL] = None
        self.after: Any = None
        self.paused = False
        self.stopped = False

    def play(self, source: Any, *, after: Any = None, **_: Any) -> None:
        if not self.connected:
            self.world.refused_by_voice()
            raise VoiceRefused("Not connected to voice.")
        if self.song is not None:
            raise discord.ClientException("Already playing audio.")
        source._frames_read = 500
        self.song, self.after, self.paused = source, after, False
        self.stopped = False
        self.world.hears(source)

    def ended(self, error: Optional[Exception] = None) -> None:
        song, after = self.song, self.after
        self.song = self.after = None
        after(error)
        song.cleanup()  # the player thread's last act

    async def disconnect(self, *, force: bool = False) -> None:
        self.torn_down = any(p.over and not p.ended for p in self.world.players)
        self.lost()
        self.world.guild.me.voice = None

    def lost(self) -> None:
        """This connection is over, and the guild has no voice client."""
        self.stopped, self.connected = True, False
        if self.song is not None:
            self.ended()
        if self.world.guild.voice_client is self:
            self.world.guild.voice_client = None

    async def move_to(self, channel: Any, **_: Any) -> None:
        self.channel = channel

    def stop(self) -> None:
        self.stopped = True

    def audible(self) -> Optional[YTDL]:
        return None if self.stopped else self.song

    def can_end(self) -> bool:
        """Whether the song may end now: a paused one sends no audio until stopped,
        and a dropped connection sends none."""
        return (
            self.song is not None
            and self.connected
            and (self.stopped or not self.paused)
        )

    def pause(self) -> None:
        self.paused = self.song is not None

    def resume(self) -> None:
        self.paused = False

    def is_paused(self) -> bool:
        return self.audible() is not None and self.paused

    def is_playing(self) -> bool:
        return self.audible() is not None and not self.paused

    def is_connected(self) -> bool:
        return self.connected

    def __del__(self) -> None: ...


class Member(discord.Member):
    """A guild member: the user who runs every command, or the bot itself."""

    id = 0
    bot = False
    display_name = "user"
    mention = "@user"
    voice = None

    def __init__(self, id: int, guild: Any = None, *, bot: bool = False) -> None:
        self.id = id
        self.bot = bot
        self.guild = guild
        self.voice: Any = None

    def __str__(self) -> str:
        return self.display_name

    def __hash__(self) -> int:
        return self.id


class Room(discord.VoiceChannel):
    """The voice channel."""

    members: Any = ()

    def __init__(self, guild: Any) -> None:
        self.id, self.name, self.guild, self.bitrate = 5, "music", guild, 128000

    async def connect(self, *, timeout: float, **_: Any) -> Voice:
        # discord.py registers the client on the guild before the handshake. Nothing but
        # a cancel stops a join: one whose client was taken off the guild carries on,
        # and when it times out it has the bot leave and takes off the client the guild
        # has by then.
        guild, world = self.guild, WORLD
        if guild.voice_client is not None:
            raise VoiceRefused("Already connected to a voice channel.")
        voice = guild.voice_client = Voice(world, self, connected=False)
        plays = world.cog._plays._guilds.get(GUILD)
        tracked = plays is not None and plays.join is asyncio.current_task()
        joins, this = world.joins, (world.loop.time() + timeout, voice)
        joins.append(this)
        try:
            outcome = await world.outside("the bot joins voice", ("ok", NO_JOIN))
        finally:
            joins.remove(this)
        if guild.voice_client is not voice and not (tracked and voice.torn_down):
            world.blame(OUTLIVED)
        if outcome == NO_JOIN:
            world.rejoins = False
            voice.lost()
            world.stranded |= guild.voice_client is not None
            guild.voice_client = None
            raise JoinTimedOut
        world.stranded |= guild.voice_client is not voice
        voice.connected = voice.worked = True
        guild.me.voice = SimpleNamespace(channel=self)
        if _USER.voice is None:
            world.blame(EMPTY_ROOM)
        return voice


class Text(discord.TextChannel):
    """The text channel the bot answers in."""

    def __init__(self, guild: Any) -> None:
        self.id, self.name, self.guild = 3, "general", guild

    async def send(self, *_: Any, embed: Any = None, **__: Any) -> Any:
        WORLD.told += _tells(embed)
        return SimpleNamespace(id=8, channel=self, edit=_nothing, delete=_nothing)


class Ctx:
    """What discord.py hands a command."""

    prefix, is_valid, trace_id = "-", True, ""

    def __init__(self, world: World, command: Any, kwargs: dict[str, str]) -> None:
        self.kwargs = kwargs
        self.bot, self.cog, self.guild = world.bot, world.cog, world.guild
        self.channel, self.author = world.text, _USER
        self.command = SimpleNamespace(
            name=command.name,
            extras=command.extras,
            signature="",
            reset_cooldown=lambda _: None,
        )
        self.message = SimpleNamespace(
            id=9, created_at=_ASKED, add_reaction=_nothing, channel=world.text
        )
        self.replies = 0

    @property
    def voice_client(self) -> Any:
        return self.guild.voice_client

    async def send(self, *_: Any, embed: Any = None, **__: Any) -> None:
        self.replies += 1
        said = json.dumps(embed.to_dict()) if embed is not None else ""
        WORLD.answered(n for n in WORLD.asked if re.search(rf"\b{n}(?![\w'])", said))

    async def invoke(self, command: Any) -> None:
        await command.callback(self.cog, self)


async def _nothing(*_: Any, **__: Any) -> None: ...


def _tells(embed: Any) -> bool:
    """Whether a message says something went wrong; those are the red ones."""
    return embed is not None and embed.colour == discord.Color.red()


_ASKED = datetime.datetime.fromtimestamp(CLOCK, datetime.UTC)
_USER = Member(7)
LEFT = 99  # the id of someone who queued a song and then left the server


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


def older_entry(name: str) -> bytes:
    """A saved song as 2.5.1 wrote it, queued by someone who has since left."""
    return json.dumps(
        {
            "type": "qobj",
            "webpage_url": f"https://song/{name}",
            "title": name,
            "requester_id": LEFT,
            "ts": None,
            "user_input": f"https://song/{name}",
            "duration": 180,
            "uploader": None,
            "thumbnail": None,
            "persisted": True,
            "interjected": False,
            "is_resume": False,
            "start_paused": False,
        },
        separators=(",", ":"),
    ).encode()


def history_row(name: str) -> bytes:
    """A play that finished before this process started."""
    return guild_state.HistoryEntry.from_queue_object(
        dataclasses.replace(song(name), played_at=CLOCK - 500), guild_id=GUILD
    ).to_redis()


class Player(musicplayer.MusicPlayer):
    """The real player. Only what talks to Discord's chat is replaced."""

    world: World

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.world = WORLD
        self.world.players.append(self)
        self.play_next = _SongWait()
        builder = asyncio.current_task()
        if builder is not None and self._cog.mps.get(GUILD) is not None:
            if builder.get_coro().__qualname__ == "restore_guild":
                self.world.blame(TWO_PLAYERS)
        self.over = self.ended = False  # a teardown has begun on it, and returned
        ending = [p for p in self.world.players if p.over]
        if any(not p.ended or p.queue._mutex.locked() for p in ending):
            self.world.blame(OVERLAP)

    async def _send_now_playing(self, song: YTDL) -> None:
        await self.world.outside("Discord posts the Now Playing card", ("ok",))

    async def _cancel_progress_task(self) -> None:
        await super()._cancel_progress_task()
        # The loop's first step after a song ends. Only that call may raise: the error
        # handler calls this too, with current_song set only if the song got this far.
        world = self.world
        if world.allowance[ERROR] and self.play_next.is_set() and self.current_song:
            if await world.outside("the loop wraps up", ("ok", ERROR)) == ERROR:
                world.blame(ERROR_ROW, self.current_song.title)
                if (ready := prepared(self)) is not None:
                    world.blame(SHIFTED, label(ready.queued))
                raise Injected

    def cleared_as_it_opened(self) -> bool:
        """Whether the song in hand has yet to start and a -clear has taken it."""
        opening = self.current_song is not None and not self._song_started
        return opening and not self.queue.claim_outstanding()

    async def interject(self, *args: Any, **kwargs: Any) -> Any:
        playing = self.current_song
        unstarted = playing is not None and not playing.played_at
        cleared = self.cleared_as_it_opened()
        try:
            outcome = await super().interject(*args, **kwargs)
        except asyncio.CancelledError:
            if playing is not None:
                self.world.blame(CUT_SHORT, playing.title)
            raise
        if unstarted and outcome is not None:
            self.world.blame(EARLY_REST, playing.title)
        if cleared and outcome is not None:
            self.world.blame(FLUSHED_TWICE, playing.title)
        return outcome

    async def _quiet(self, *_: Any, **__: Any) -> None: ...

    async def send_with_np(self, *_: Any, embed: Any = None, **__: Any) -> None:
        self.world.told += _tells(embed)

    async def repin_now_playing(self) -> bool:
        return True

    def _fire_pause_state_updates(self) -> None: ...

    def ensure_prefetch(self) -> Any:
        WORLD.primed = True
        return super().ensure_prefetch()

    async def update_activity(self, song: Any = None) -> None:
        if song is None and self.world.slow and not self.world.over:
            await self.world.outside("Discord clears the presence", ("ok",))

    _announce_resume = _announce_start_offset = _quiet
    _dispose_previous_np_card = _retire_np_host = rehost_np_after_resume = _quiet
    _heartbeat_updater = _warm_stream = _quiet
    _drop_unplayable_stream_cache = _quiet

    async def _restore_state(self) -> None:
        await super()._restore_state()
        self.world.restored(self)


def prepared(mp: musicplayer.MusicPlayer) -> Optional[YTDL]:
    """The song the player holds ready to play next."""
    task = mp._prefetch_task
    if task is None or not task.done() or task.cancelled() or task.exception():
        return None
    return task.result()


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
    stream = YTDL(channel, "u", data=data, queued=source)
    WORLD.streams.append(stream)
    if all(p._player is not asyncio.current_task() for p in WORLD.players):
        WORLD.preloads.append(stream)
    return stream


async def _yt_source(requester: Any, search: str, **_: Any) -> QueueObject:
    name = search.removeprefix("ytsearch:")
    outcome = await _lookup(f"search for {name}")
    if outcome == FAILS:
        WORLD.failed.add(name)
        raise Injected("no result")
    return song(name)


async def _prefetch_stream(source: QueueObject, **_: Any) -> Optional[QueueObject]:
    """The check that a song can play, before --now stops the one playing."""
    return source if await _lookup(f"check that {source.title} plays") == "ok" else None


def _cleanup_stream(stream: YTDL) -> None:
    """ffmpeg's end, which a real source reaches through cleanup()."""
    WORLD.streams = [s for s in WORLD.streams if s is not stream]


def _counted(insert: Any) -> Any:
    """The real put or put_front, counting what it is given and, until it returns,
    what it is still inserting."""

    async def wrapper(self: Any, items: Any, **kwargs: Any) -> Any:
        names = [label(i) for i in items]
        WORLD.asked -= set(names)
        WORLD.queued.update(names)
        WORLD.inserting.update(names)
        try:
            reply = await insert(self, items, **kwargs)
            if any(i.stream_attempts for i in items):
                if label(WORLD.refused) in WORLD.blamed.get(CLEARED_RETRY, ()):
                    WORLD.defied.append(label(WORLD.refused))
                WORLD.refused = None  # its retry is on the queue
            return reply
        except asyncio.CancelledError:
            # Cut off before it put them anywhere: by the bound on a -play's insert,
            # whose reply says so, or by a teardown while the loop re-queued the song
            # that was playing, which the end of a session does not keep.
            WORLD.blame(INSERT_CUT_OFF, *names)
            nowhere = WORLD.owed() - WORLD.held()
            WORLD.queued -= nowhere & collections.Counter(names)
            raise
        finally:
            WORLD.inserting.subtract(names)

    return wrapper


def _judged(remove: Any) -> Any:
    """The real remove or remove_positions, noting a song it kept as starting while
    another song plays. Only the loop starts a song, inside the mutex hold the removal
    chose under, so a song playing here was already playing when it chose."""

    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        outcome = await remove(self, *args, **kwargs)
        playing = WORLD.voice and WORLD.voice.song
        if (outcome.blocked or outcome.starting) and playing:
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


def _taken_out(remove: Any) -> Any:
    """The real remove or remove_positions, counting what a command took."""

    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        outcome = await remove(self, *args, **kwargs)
        WORLD.gone.update(label(item) for item in outcome.removed)
        return outcome

    return wrapper


def _emptied(clear: Any, write_mirror: Any) -> tuple[Any, Any]:
    """The real clear, counting what it took, and the queue write in the middle of it.
    By that write the queue in memory is empty."""
    clearing: dict[Any, Any] = {}  # the task -> the refused song in no list by then

    async def wrapper(self: Any) -> Any:
        task = asyncio.current_task()
        clearing[task] = None
        try:
            cleared = await clear(self)
        finally:
            refused = clearing.pop(task)
        WORLD.gone.update(label(item) for item in cleared)
        # With it went what only a stale saved list still held.
        WORLD.gone.update(WORLD.owed() - WORLD.held() - WORLD.inserting)
        if refused is not None and WORLD.refused is refused:
            WORLD.blame(CLEARED_RETRY, label(refused))
        return cleared

    async def written(self: Any, **kwargs: Any) -> Any:
        if (task := asyncio.current_task()) in clearing:
            clearing[task] = WORLD.refused
        return await write_mirror(self, **kwargs)

    return wrapper, written


def _given_up(finish: Any) -> Any:
    """The real finish_failed_dequeue, marking its task as giving a song up."""

    async def wrapper(self: Any, item: Any, *, context: str, **kwargs: Any) -> None:
        task = asyncio.current_task()
        WORLD.failing[task] = (context, None)
        try:
            await finish(self, item, context=context, **kwargs)
        except asyncio.CancelledError:
            if item is not None and item.played_at:
                WORLD.blame(RETIRE_CUT_OFF, item.title)
            raise
        finally:
            _, retired = WORLD.failing.pop(task, (context, None))
        # An error in the loop comes after the start settled the claim: no -clear took it.
        cleared = retired is None and context != "unhandled loop error"
        if cleared and item is not None and item.played_at:
            WORLD.blame(FLUSHED_TWICE, item.title)

    return wrapper


def _released(release: Any) -> Any:
    """The real try_release, counting the song it retires for a task giving it up."""

    def wrapper(self: Any) -> bool:
        head = self._items[0] if self._cursor else None
        task = asyncio.current_task()
        released = release(self)
        if released and task in WORLD.failing:
            context, _ = WORLD.failing[task]
            WORLD.failing[task] = (context, label(head))
            WORLD.gives_up(label(head), silently=context == "prefetch failure")
        return released

    return wrapper


def _ends(cleanup: Any) -> Any:
    """MusicBot.cleanup, telling the world the session is over as it starts and what
    that left owed once it returns."""

    async def wrapper(cog: Any, guild: Any) -> None:
        mp = cog.mps.get(guild.id)
        if mp is not None:
            WORLD.session_ending(mp)
        await cleanup(cog, guild)
        if mp is not None:
            WORLD.session_ended(mp)

    return wrapper


class _Task(asyncio.Task[Any]):
    def cancel(self, msg: Any = None) -> bool:
        waiter = self._fut_waiter
        loops = [p._player for p in WORLD.players]
        if self in loops and isinstance(waiter, asyncio.Task):
            if waiter.get_coro().__qualname__.endswith("_prefetch_next_song"):
                WORLD.blame(DEAF)
        return super().cancel(msg)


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


def _rows(push: Any) -> Any:
    """The real history push, counting the rows each play is given."""

    async def wrapper(self: Any, entry: Any) -> Any:
        world = WORLD
        play = (entry.played_at, entry.webpage_url)
        world.rows[play] += 1
        world.writing.append(entry.title)
        try:
            reply = await push(self, entry)
        finally:
            world.writing.remove(entry.title)
        world.landed.add(play)
        return reply

    return wrapper


def heard(song: YTDL) -> bool:
    return song._frames_read > 0 or (song.is_resume and song.start_offset > 0)


@contextlib.asynccontextmanager
async def _no_typing(_: Any) -> Any:
    yield


def install() -> None:
    """Point the real modules at the replacements above. Once per process."""
    queue = guild_queue.GuildQueue
    queue.put = _counted(queue.put)
    queue.put_front = _counted(queue.put_front)
    queue.remove = _judged(_taken_out(queue.remove))
    queue.remove_positions = _judged(_taken_out(queue.remove_positions))
    queue.clear, queue._write_mirror = _emptied(queue.clear, queue._write_mirror)
    queue.finish_failed_dequeue = _given_up(queue.finish_failed_dequeue)
    queue.try_release = _released(queue.try_release)
    store = redis_client.GuildRedisStore
    store.push_history = _rows(store.push_history)
    store.heartbeat = _nothing  # the position a song resumes from is not checked
    musicbot.MusicBot.cleanup = _ends(musicbot.MusicBot.cleanup)
    musicbot.MusicPlayer = recovery.MusicPlayer = Player
    discord.FFmpegOpusAudio.__init__ = lambda *a, **k: None
    YTDL.cleanup = _cleanup_stream
    YTDL.__del__ = lambda *a: None
    YTDL.yt_stream = staticmethod(_yt_stream)
    YTDL.yt_source = staticmethod(_yt_source)
    YTDL.prefetch_stream = staticmethod(_prefetch_stream)
    clock = SimpleNamespace(
        time=lambda: CLOCK + sum(WORLD.plays.values()),
        monotonic=lambda: CLOCK,
        perf_counter=lambda: CLOCK,
    )
    join_command.send_latency_line = _nothing
    # Any reorder will do, and one fixed reorder keeps every run the same.
    guild_queue.random = SimpleNamespace(shuffle=lambda xs: xs.reverse())
    redis_client.secrets = SimpleNamespace(token_hex=lambda _: f"process {WORLD.runs}")
    ours = [m for name, m in sys.modules.items() if name.startswith("src.")]
    for module in ours:
        if hasattr(module, "log"):
            module.log = _Log()
        if getattr(module, "time", None) is time:
            module.time = clock
        if hasattr(module, "background_typing"):
            module.background_typing = _no_typing
    signal.signal(signal.SIGVTALRM, _froze)


WORLD: World


# ── The world ────────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class Waiting:
    name: str
    outcomes: tuple[str, ...]
    reply: asyncio.Future[str]


class World:
    """One run of one scenario. `allowance` says how often each thing outside may go
    wrong. A session scenario runs the real command bodies and restarts through
    restore_guild(); the others start and restart in voice, and drive the player."""

    def __init__(
        self,
        songs: list[QueueObject],
        commands: dict[str, Any],
        allowance: dict[str, int],
        *,
        slow: bool = False,
        session: bool = False,
        away: bool = False,
        parked: bool = False,
        older: bool = False,
    ) -> None:
        global WORLD
        WORLD = self
        self.slow = slow  # the steps as a song ends each take a round trip
        self.session = session
        self.loop = StepLoop()
        asyncio.events._set_running_loop(self.loop)
        self.tasks: list[asyncio.Task[Any]] = []
        self.born = 0  # where the running process's tasks start in self.tasks
        self.runs = 0  # how many processes there have been
        self.loop.set_task_factory(self._track)
        self.loop.set_exception_handler(lambda _, c: CRASHES.append(str(c)))
        self.waiting: list[Waiting] = []
        self.waits: dict[int, int] = {}  # a future -> the live task waiting on it
        self.closing = False
        self.allowance = collections.Counter(allowance)
        self.commands = commands  # still to be run
        self.running: dict[str, asyncio.Task[Any]] = {}
        self.cut_off: set[str] = set()  # the ones a dead process was running
        self.contexts: dict[str, Ctx] = {}
        # ── what happened, for the promises ──
        self.queued: collections.Counter[str] = collections.Counter()
        self.plays: collections.Counter[str] = collections.Counter()
        # Copies that left the queue without playing: a command took them, or the bot
        # gave up on them, which gave_up counts on its own for one process.
        self.gone: collections.Counter[str] = collections.Counter()
        self.gave_up: collections.Counter[Any] = collections.Counter()
        # Tasks giving a song up, with why, and its name once it is off the queue.
        self.failing: dict[Any, tuple[str, Optional[str]]] = {}
        self.told = 0  # messages the bot sent the channel unasked, in this process
        self.named: set[str] = set()
        self.asked: set[str] = set()  # new songs, until queued or refused in a reply
        self.failed: set[str] = set()  # songs a lookup failed for
        self.kept: list[str] = []
        self.inserting: collections.Counter[str] = collections.Counter()
        self.unparked: set[str] = set()  # songs whose refused start parked nothing
        self.waited = False  # the loop has reached play_next.wait() for the last play
        self.start_known = False  # the bot has the reply to the last play's start
        self.primed = False  # loading the next song was asked for since that play
        self.parked_late = (
            False  # that start parked the song after a command stopped it
        )
        self.started = False  # the last play's start transaction has parked it
        self.expected: Optional[list[str]] = None  # what the last restore read
        self.misrestored: Optional[str] = None
        self.blinded = False  # a restart's read failed; the four below are from then
        self.unread: collections.Counter[str] = collections.Counter()
        self.played_then: collections.Counter[str] = collections.Counter()
        self.queued_then: collections.Counter[str] = collections.Counter()
        self.gone_then: collections.Counter[str] = collections.Counter()
        self.refused: Any = None  # a song YouTube refused, until its retry is queued
        self.defied: list[str] = []  # songs that came back after a -clear
        self.sounds: list[YTDL] = []  # everything vc.play() was given
        self.sounds_then = 0  # how many of `sounds` a dead process played
        self.rows: collections.Counter[Any] = collections.Counter()  # begun, per play
        self.landed: set[Any] = set()  # plays whose row was written to the end
        self.writing: list[str] = []  # the songs whose row is being written
        self.streams: list[YTDL] = []  # ffmpeg processes still running
        self.preloads: list[YTDL] = []  # everything a preload opened, not the loop
        self.over = False  # the last session has been told to end
        self.walked_out = False  # it left for being alone, and it was not
        self.stranded = False  # a join outlived the session that began it
        # When each join under way gives up, and its connection.
        self.joins: list[tuple[float, Voice]] = []
        self.rejoins = False  # a restart is to rejoin voice by itself
        self.died_restoring = False  # the last process died holding the restart's lock
        self.after_end: list[str] = []  # what a loop already cancelled went on to play
        # What the bot is known to do wrong, by cause, with the songs it did it to.
        self.blamed: dict[str, set[str]] = {}
        self.redis = Redis(self)
        CRASHES.clear()
        self.guild = SimpleNamespace(
            id=GUILD,
            me=Member(8, bot=True),
            owner=None,
            voice_client=None,
            get_member={_USER.id: _USER}.get,
            change_voice_state=_nothing,
        )
        self.room, self.text = Room(self.guild), Text(self.guild)
        self.room.members = [self.guild.me, _USER]
        _USER.guild, _USER.voice = self.guild, SimpleNamespace(channel=self.room)
        rooms = {self.room.id: self.room, self.text.id: self.text}
        self.guild.get_channel = rooms.get
        for item in songs:
            self.queued[label(item)] += 1
            if item.persisted:
                entry = guild_queue._to_entry(item).to_redis()
                self.redis.queue.append(older_entry(item.title) if older else entry)
        if away:
            # The bot is out of voice, its last session's queue saved, and perhaps the
            # song a crash cut off still parked.
            if parked:
                self.redis.state[PARKED] = self.redis.queue.pop(0)
            self.redis.history = [history_row("Z")]
            self._boot()
        elif older:
            if parked:
                self.redis.state[PARKED] = self.redis.queue.pop(0)
            self._join_state()
            self._boot()
            self._connect()
            self._build().start()
        else:
            self._join_state()
            self._boot()
            self._connect()
            mp = self._build()
            mp.queue._items.extend(songs)
            mp.queue._sync_wake()
            mp._restore_complete.set()
            mp._playback_gate.set()
            mp._player = self.loop.create_task(mp.loop())
        self.settle()

    def _join_state(self) -> None:
        """The channels a session saves, which a restart rejoins by."""
        fields = guild_state.StateField
        for field, channel in (
            (fields.VOICE_CHANNEL_ID, self.room),
            (fields.TEXT_CHANNEL_ID, self.text),
        ):
            self.redis.state[field.encode()] = str(channel.id).encode()

    def _boot(self) -> None:
        """A process of its own: the bot, its cog, and no voice connection."""
        self.runs += 1
        self.guild.voice_client = self.guild.me.voice = None
        self.players: list[Player] = []
        self.joins = []
        self.streams = []
        self.over = False
        settings = SimpleNamespace(
            idle_timeout_secs=lambda _: 300.0,
            alone_timeout_secs=lambda _: ALONE_SECS,
            np_refresh_secs=lambda _: 1e9,
            slow_notice_secs=lambda _: None,
            queue_progress_delay_secs=lambda _: None,
            # The restore's settings leg: nothing cached, nothing stored.
            peek=lambda _: None,
            reading=contextlib.nullcontext,
            seed=lambda *a, **k: frozenset(),
        )
        self.bot = Bot(self)
        # The real cog, built without discord.py's copy of every command.
        cog = self.cog = object.__new__(musicbot.MusicBot)
        cog.bot, cog.redis, cog.spotify = self.bot, self.redis, None
        cog.mps, cog._active_spans, cog._restore_tasks = {}, {}, set()
        cog._plays = play_placement.PlayRegistry()
        cog.voice_watchdog = recovery.VoiceWatchdog(cog)
        cog.guild_settings = settings
        cog.debug_settings = SimpleNamespace(
            decorate=lambda *a, **k: None, footer=lambda *a, **k: None
        )

    def _connect(self) -> None:
        """Already in voice, as restore_guild leaves it before it builds the player."""
        self.guild.voice_client = Voice(self, self.room)
        self.guild.me.voice = SimpleNamespace(channel=self.room)

    def _build(self) -> Player:
        mp = Player(self.bot, self.guild, self.text, self.cog, redis=self.redis)
        self.cog.mps[GUILD] = mp
        return mp

    @property
    def mp(self) -> Optional[Player]:
        """The guild's player, None between sessions."""
        return self.cog.mps.get(GUILD)

    @property
    def queue(self) -> Any:
        return self.mp.queue

    @property
    def voice(self) -> Optional[Voice]:
        return self.guild.voice_client

    @property
    def place(self) -> asyncio.Lock:
        """PlayRegistry's place lock, which every -play insert takes."""
        plays = self.cog._plays._guilds
        return plays.setdefault(GUILD, play_placement._GuildPlays()).lock

    def _track(self, loop: Any, coro: Any, **kw: Any) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = _Task(coro, loop=loop, **kw)
        self.tasks.append(task)
        return task

    def name(self, name: str) -> str:
        """A name for a song a command is about to ask for, unlike any before it."""
        while name in self.named:
            name += "'"
        self.named.add(name)
        self.asked.add(name)
        return name

    def new(self, name: str) -> QueueObject:
        """A song a command is about to queue."""
        return song(self.name(name))

    def answered(self, names: Iterable[str]) -> None:
        """A reply told the user what became of these songs."""
        self.asked -= set(names)

    async def invoke(self, name: str, **kwargs: Any) -> None:
        """A command as discord.py dispatches it: its own voice check, the cog's hook,
        which builds a player for most commands, the body, and the hook after it."""
        command = getattr(musicbot.MusicBot, name)
        busy = [c for c in self.contexts.values() if c.command.name == name]
        if command._max_concurrency is not None and busy:
            return
        ctx = Ctx(self, command, kwargs)
        key = f"{name} {kwargs}"
        self.contexts[key] = ctx
        try:
            if command._before_invoke is not None:
                await self.cog.validate_commands(ctx)
            await self.cog.cog_before_invoke(ctx)
            try:
                await command.callback(self.cog, ctx, **kwargs)
            finally:
                await self.cog.cog_after_invoke(ctx)
        except dpy.CommandError:
            pass
        finally:
            self.contexts.pop(key, None)
            if ctx.replies:
                self.answered(kwargs.get("url", "").split())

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

    # ── What the promises are told ───────────────────────────────────────────────

    def blame(self, cause: str, *names: str) -> None:
        """A known bug just happened, to these songs."""
        self.blamed.setdefault(cause, set()).update(names)

    def blamed_for(self, name: str, *causes: str) -> Optional[str]:
        """Which of these known bugs happened to this song, if any did."""
        return next((c for c in causes if name in self.blamed.get(c, ())), None)

    def gives_up(self, name: str, *, silently: bool) -> None:
        """The bot took a song off the queue because it would not play."""
        self.gone[name] += 1
        self.gave_up[name, silently] += 1

    def hears(self, source: YTDL) -> None:
        """vc.play() took a song."""
        name = label(source.queued)
        self.plays[name] += 1
        if self.refused and name == f"{self.refused.title} (rest of it)":
            self.refused = None  # an interjection's tail was its retry
        self.sounds.append(source)
        self.waited = self.started = self.start_known = self.parked_late = False
        self.primed = False
        if asyncio.current_task().cancelling():
            self.after_end.append(name)
        elif self.over:
            self.blame(STOP_ROW, name)

    def refused_by_voice(self) -> None:
        """The loop had a song to play and no voice connection to play it on."""
        for mp in self.players:
            if mp._player is asyncio.current_task() and mp.current_song is not None:
                self.blame(VOICELESS, label(mp.current_song.queued))

    def session_ending(self, mp: Player) -> None:
        """A teardown has begun: -stop, a timeout, an eject, a failed join."""
        self.over = mp.over = True
        ender = asyncio.current_task().get_coro().__qualname__
        if "_countdown" in ender and _USER.voice is not None:
            self.walked_out = True
        self.rejoins = False
        self.gave_up.clear()  # nobody is owed a message about a session they ended
        self.told = 0
        self.blame(ROW_CUT_OFF, *self.writing)
        if mp.playback_holds:
            self.blame(UNANSWERED, *self.asked)
        for item in mp.queue._items:
            if not item.persisted:
                self.blame(UNSAVED_HEAD, label(item))
        if not mp._restore_complete.is_set() and (parked := self.redis.parked()):
            self.blame(UNSAVED_HEAD, parked)
        rest = mp.current_song
        if rest is not None and rest.is_resume:
            if label(rest.queued) in self.redis.listed():
                self.blame(EARLY_ROW, rest.title)
            if mp.cleared_as_it_opened():
                self.blame(FLUSHED_TWICE, rest.title)
        if mp.queue.mirror_dirty:
            self._saved_with_its_row()

    def _saved_with_its_row(self) -> None:
        """Mark the rests the stale saved queue holds though their row is written."""
        for play, title in self.redis.rests():
            if play in self.rows:
                self.blame(EARLY_ROW, title)

    def session_ended(self, mp: Player) -> None:
        """The teardown returned. What a stale saved list holds is what is owed, as
        across a crash."""
        mp.ended = True
        if mp.queue.mirror_dirty:
            self._owe_what_is_saved()

    def _owe_what_is_saved(self) -> None:
        saved = collections.Counter(self.saved())
        for name in {*self.queued, *saved}:
            self.queued[name] = self.plays[name] + self.gone[name] + saved[name]

    def saved(self) -> list[str]:
        """Every song Redis holds, the parked one first."""
        parked = self.redis.parked()
        return ([parked] if parked else []) + self.redis.listed()

    def held(self) -> collections.Counter[str]:
        """Every song there is a copy of, in Redis or in a player."""
        copies = collections.Counter(self.saved())
        for mp in self.players:
            copies |= collections.Counter(label(i) for i in mp.queue._items)
        return copies

    def owed(self) -> collections.Counter[str]:
        """Copies queued that have neither played nor left another way."""
        return self.queued - self.plays - self.gone

    # ── The process dying ────────────────────────────────────────────────────────

    def crash(self) -> None:
        """SIGKILL, as a deploy sends it: no handler runs. The process's memory is
        gone and its coroutines never run again; a command it had sent applied if
        its reply was what it still waited for. Redis keeps what it holds. A new
        process starts: in a session scenario it rejoins through restore_guild, in
        the others it is in voice and its player starts."""
        if self.mp is not None:
            self._owed_across_the_crash(self.mp)
            self._owed_a_retry()
        elif self.players:
            self._owe_what_is_saved()  # in a teardown, or after one
            if parked := self.redis.parked():
                self.blame(STALE_PARK, parked)
        self.allowance[CRASH] -= 1
        self.died_restoring = any(
            t.get_coro().__qualname__ == "restore_guild" and not t.done()
            for t in self.tasks[self.born :]
        )
        self.told = 0
        self.gave_up.clear()
        self.asked.clear()  # a command the process died in promised nothing
        self.cut_off |= {n for n, t in self.running.items() if not t.done()}
        self.contexts.clear()
        self.failing.clear()
        self.sounds_then = len(self.sounds)
        self.loop._scheduled.clear()  # its timers died with it
        # A row begun and not landed died with the process.
        self.rows = collections.Counter(self.landed)
        self._saved_with_its_row()
        self.waited = self.started = False
        self.born = len(self.tasks)
        self.waiting = []
        self.inserting.clear()
        self.refused = None
        self._boot()
        if self.session:
            self.rejoins = bool(self.saved())
            self.loop.create_task(recovery.restore_guild(self.cog, self.guild))
        else:
            self._connect()
            self._build().start()

    def _owed_across_the_crash(self, mp: Player) -> None:
        """Carry the count of what is owed over the crash. The song it cut off owes
        its rest, unless an interjection's tail for it is saved already; a song whose
        start transaction had not landed is still queued, so it owes a replay even
        if it has ended. A command still running had not replied, so it promised
        nothing: a song it was putting is owed only as far as Redis kept a copy, and
        one it was taking out stays out if Redis lost it. A song a restart re-queued
        from the parked slot is in memory only until it starts, and is not owed again
        (at-most-once). A flagged mirror is one the bot knew was wrong after a failed
        write, so what Redis holds is what is owed."""
        if mp.queue.mirror_dirty:
            self._owe_what_is_saved()
            return
        listed = self.redis.listed()
        parked = self.redis.parked()
        saved = collections.Counter(self.saved())
        for _, name in self.failing.values():
            # Given up on in memory only: the saved list still has it.
            if name is not None and saved[name] > self.owed()[name]:
                self.gone[name] -= 1
        again = self.voice.audible() if self.voice else None
        if again is not None and f"{again.queued.title} (rest of it)" in listed:
            again = None
        starting = mp.current_song if mp._song_started else None
        if starting is not None and self.started:
            # Its start landed, so an entry with its label is an interjection's
            # tail, owed on its own.
            starting = None
        if again is None and starting is not None and label(starting.queued) in listed:
            again = starting
        if (
            again is not None
            and not saved[label(again.queued)]
            and label(again.queued) in self.unparked
        ):
            # Its start transaction was refused, so nothing saved it: no recovery.
            again = None
        if again is not None:
            self.queued[label(again.queued)] += 1
        stale = parked is not None and (again is None or label(again.queued) != parked)
        # Also excused: a song whose record's delete is on its way.
        deleting = any(w.name == DELETES and not w.reply.done() for w in self.waiting)
        if stale and (self.parked_late or not self.waited or deleting):
            self.blame(STALE_PARK, parked)
        unsaved = {*+self.inserting}
        unsaved |= {label(i) for i in mp.queue._items if not i.persisted}
        for name in unsaved:
            most = self.plays[name] + self.gone[name] + saved[name]
            self.queued[name] = min(self.queued[name], most)
        if self.under_way("-remove", "-clear", "-jump"):
            memory = set(self.memory())
            for name, count in self.owed().items():
                if not saved[name] and name not in memory:
                    self.gone[name] += count

    def under_way(self, *commands: str) -> bool:
        """Whether this process is still running one of these."""
        busy = {n for n, t in self.running.items() if not t.done()}
        return any(n.startswith(commands) for n in busy - self.cut_off)

    def _owed_a_retry(self) -> None:
        """A song YouTube refused, whose retry was not on the queue yet, still owes
        its play. An interjection's saved tail is that retry."""
        refused, self.refused = self.refused, None
        if refused is None or f"{refused.title} (rest of it)" in self.redis.listed():
            return
        name, rest = label(refused), f"{refused.title} (rest of it)"
        if {name, rest} & self.unparked or self.gone[name] or self.gone[rest]:
            return
        if self.blamed_for(name, CLEARED_RETRY):
            return
        saved = self.saved().count(name)
        if not saved:
            if self.under_way("-clear"):
                return
            self.blame(UNSAVED_RETRY, name)
        least, most = self.plays[name] + 1, self.plays[name] + saved
        self.queued[name] = max(least, min(self.queued[name] + 1, most))

    def restored(self, mp: Player) -> None:
        """A player's restore just returned. It queues what it read."""
        memory = [label(i) for i in mp.queue._items]
        if not self.blinded and memory != self.expected:
            self.misrestored = (
                f"Redis held {self.expected} and the restart queued {memory}"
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
            limited = (o for o in w.outcomes if o in _LIMITED)
            spent = {o for o in limited if not self.allowance[o]}
            if twin and w.name == DELETES:
                continue  # sent later, so it lands later
            found.extend(f"{name}: {o}" for o in w.outcomes if o not in spent)
        voice, here = self.voice, _USER.voice is not None
        if voice is not None and voice.can_end():
            found.append(self._song_ends())
            if self.allowance[DEAD]:
                found.append(self._dies())
        if voice is not None and not voice.connected and self.dropped:
            found.extend((RECONNECT, GONE))
        if here:
            found.extend(f"user runs {c}" for c in self.commands)
        else:
            found.append(RETURN)
        if self.allowance[TIME] and (timers := self.loop.timers()):
            # A join gives up by itself before a later timer can run out.
            if all(self.loop.now + timers[0] <= d for d, _ in self.joins):
                found.append(f"{timers[0]:g} s {TIME}")
        if voice is not None and voice.connected:
            found.extend(e for e in (DROP, EJECT) if self.allowance[e])
        if here and self.allowance[LEAVE]:
            found.append(LEAVE)  # before the bot has joined too
        if self.allowance[CRASH]:
            found.append(CRASH)
        return found

    @property
    def dropped(self) -> bool:
        """Whether a connection that had worked is down."""
        here = self.guild.me.voice is not None
        return here and self.voice.worked and not self.voice.connected

    def waits_for_nobody(self) -> bool:
        """Whether a session is alone in voice and not counting down to leave."""
        joined = self.voice is not None and self.voice.connected
        live = self.mp is not None and not self.mp.over and _USER.voice is None
        return joined and live and GUILD not in self.cog.voice_watchdog._countdowns

    def quiet(self) -> bool:
        """Nothing is on its way: what happens next is up to a user, or is a fault."""
        voice = self.voice
        paused = voice is not None and voice.is_paused()
        return not (
            paused
            or any(not w.reply.done() for w in self.waiting)
            or (voice is not None and (voice.can_end() or self.dropped))
        )

    def _song_ends(self) -> str:
        return f"{label(self.voice.song.queued)} ends"

    def _dies(self) -> str:
        return f"{label(self.voice.song.queued)}: {DEAD}"

    def fire(self, event: str) -> None:
        voice = self.voice
        if event == CRASH:
            self.crash()
        elif event.startswith("user runs "):
            name = event.removeprefix("user runs ")
            command = self.commands.pop(name)
            self.running[name] = self.loop.create_task(self._command(name, command))
        elif event.endswith(f" s {TIME}"):
            self.allowance[TIME] -= 1
            self.loop.now += self.loop.timers()[0]
            self.loop._run_once()
        elif event in (DROP, EJECT, LEAVE, RETURN, RECONNECT, GONE):
            self._voice_event(event)
        elif voice and voice.song is not None and event == self._song_ends():
            voice.ended()
        elif voice and voice.song is not None and event == self._dies():
            self.allowance[DEAD] -= 1
            voice.song._frames_read = 0
            self.refused = voice.song.queued
            voice.ended(discord.ClientException("ffmpeg exited with 8"))
        else:
            name, _, outcome = event.rpartition(": ")
            base, _, twin = name.partition(" #")
            same = [w for w in self.waiting if w.name == base]
            same[int(twin) - 1 if twin else 0].reply.set_result(outcome)
            if outcome in (REFUSED, LOST):
                self.allowance[REFUSED] -= 1
                self.allowance[LOST] -= 1
            elif outcome in _LIMITED:
                self.allowance[outcome] -= 1

    async def _command(self, name: str, body: Any) -> None:
        # In the scenarios that drive the player, a command runs on the player there
        # was when it was typed, and every queue command waits for a restart to have
        # its queue back, as its body does; -stop does not.
        mp = self.mp
        if not self.session:
            if mp is None:
                return
            if name != "-stop":
                await mp._restore_complete.wait()
        await body(self, mp)

    def _voice_event(self, event: str) -> None:
        voice = self.voice
        if event in self.allowance:
            self.allowance[event] -= 1
        if event == DROP:
            voice.connected = False
        elif event == RECONNECT:
            voice.connected = True
        elif event == GONE:
            # discord.py gave up reconnecting. Discord sent no update for the bot, so
            # nothing tells the cog.
            voice.lost()
        elif event == EJECT:
            voice.lost()
            self.guild.me.voice = None
            self._moved(self.guild.me, self.room, None)
        else:
            here = self.room if event == RETURN else None
            _USER.voice = SimpleNamespace(channel=here) if here else None
            self.room.members = [self.guild.me, *([_USER] if here else [])]
            self._moved(_USER, None if here else self.room, here)

    def _moved(self, who: Member, before: Any, after: Any) -> None:
        """The gateway's voice state update, as the cog's listener is given it."""
        who.guild = self.guild
        states = (SimpleNamespace(channel=c) for c in (before, after))
        update = self.cog.voice_watchdog.on_voice_state_update(who, *states)
        self.loop.create_task(update)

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
        return [label(i) for i in self.queue._items] if self.mp is not None else []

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
        self.waits = waits
        plays = self.cog._plays._guilds.get(GUILD)
        held = [p.queue._mutex for p in self.players] + ([plays.lock] if plays else [])
        locks = [
            (lock.locked(), [waits.get(id(f)) for f in lock._waiters or ()])
            for lock in held
        ]
        voice, redis = self.voice, self.redis
        return (
            [
                (_fields(p.queue, seen), _fields(p, seen), p.over, p is self.mp)
                for p in self.players
            ],
            plays and [_canon(r, seen) for r in plays.inflight],
            plays and (_canon(plays.join, seen), _hears_first(plays.join, waits)),
            locks,
            _canon(redis.queue, seen),
            [_stack(t.get_coro(), seen) for t in live],
            [(w.name, w.reply.done(), waits.get(id(w.reply))) for w in self.waiting],
            sorted(self.allowance.items()),
            sorted(self.commands),
            sorted(self.queued.items()),
            sorted(self.plays.items()),
            sorted(self.gone.items()),
            sorted(self.gave_up.items()),
            sorted(map(str, self.failing.values())),
            sorted(self.failed),
            self.told,
            sorted(self.asked),
            self.kept,
            sorted((cause, sorted(names)) for cause, names in self.blamed.items()),
            voice
            and (
                voice.song and label(voice.song.queued),
                voice.paused,
                voice.stopped,
                voice.connected,
                voice.worked,
            ),
            self.misrestored,
            self.blinded
            and [
                sorted(c.items())
                for c in (
                    self.unread,
                    self.played_then,
                    self.queued_then,
                    self.gone_then,
                )
            ],
            sorted(self.rows.items()),
            sorted(self.landed),
            self.writing,
            [(heard(s), s.played_at) for s in self.sounds],
            self.sounds_then,
            [(label(s.queued), s in self.preloads) for s in self.streams],
            (
                self.over,
                self.walked_out,
                self.stranded,
                self.rejoins,
                self.died_restoring,
            ),
            self.primed,
            [(d - self.loop.now, v is voice, v.torn_down) for d, v in self.joins],
            self.after_end,
            self.refused and label(self.refused),
            self.defied,
            _USER.voice is not None,
            self.allowance[TIME] and self.loop.timers(),
            # A parked song matters when its delete is an event, when a restore is
            # still to read it, and when the process can die.
            (self.slow or self.session or self.allowance[BLIND] or self.blinded)
            and (redis.parked(), sorted(redis.state), redis.lock, redis.replayable()),
            # Read only when the process dies, so ignored once it no longer can.
            self.allowance[CRASH]
            and (
                redis.parked(),
                sorted((+self.inserting).items()),
                sorted(self.unparked),
                self.waited,
                self.started,
                self.start_known,
                self.parked_late,
            ),
        )


# Outcomes that happen only as often as the scenario allows.
_LIMITED = frozenset((REFUSED, LOST, FAILS, BLIND, NO_JOIN, ERROR))


class Bot:
    """What the code reads off discord.py's client."""

    user = SimpleNamespace(id=8)
    latency = 0.0
    history_drainer = None
    change_presence = staticmethod(_nothing)
    wait_until_ready = staticmethod(_nothing)

    def __init__(self, world: World) -> None:
        self.world, self.loop = world, world.loop

    @property
    def voice_clients(self) -> list[Voice]:
        return [v for v in (self.world.voice,) if v is not None]

    def is_closed(self) -> bool:
        return False

    def get_user(self, _: int) -> None:
        return None


def _fields(obj: Any, seen: dict[int, int]) -> Any:
    return [
        (name, _canon(getattr(obj, name), seen))
        for cls in type(obj).__mro__
        for name in cls.__dict__.get("__slots__", ())
        if hasattr(obj, name)
    ]


def _canon(value: Any, seen: dict[int, int], depth: int = 0) -> Any:
    if isinstance(value, bytes):
        # How long the queue was when a song joined it: for the user, not the bot.
        return _canon(value.decode(), seen)
    if isinstance(value, str):
        return re.sub(r'"queue_position":\d+,', "", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, (QueueObject, YTDL, asyncio.Task, play_placement.PlayRequest)):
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
            return (
                "stream",
                getattr(value, "_frames_read", 0),
                _canon(value.queued, seen, depth + 1),
            )
        if isinstance(value, play_placement.PlayRequest):
            return (
                "request",
                value.query,
                value.generation,
                value.queue_control,
                value.dropped_by,
                value.placed,
                WORLD.players.index(value.mp) if value.mp in WORLD.players else None,
            )
        asked = (
            value.requester.id,
            value.persisted,
            value.search,
            value.ts,
            value.stream_attempts,
            value.is_restart,
            value.start_paused,
        )
        return ("queued", label(value), value.played_at, *asked)
    if isinstance(value, Ctx):
        return ("context", value.command.name, value.replies)
    if isinstance(value, Player):
        return ("player", WORLD.players.index(value) if value in WORLD.players else -1)
    if isinstance(value, asyncio.Event):
        # In the order they wait, which is the order they will run.
        return value.is_set(), [WORLD.waits.get(id(f)) for f in value._waiters]
    if isinstance(value, (list, tuple, collections.deque)) and depth < 4:
        return [_canon(v, seen, depth + 1) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, Waiting) and depth < 4:
        return [
            (f.name, _canon(getattr(value, f.name), seen, depth + 1))
            for f in dataclasses.fields(value)
            if f.name != "queue_position"
        ]
    if isinstance(value, dict) and depth < 4:
        return [
            (_canon(k, seen, depth + 1), _canon(v, seen, depth + 1))
            for k, v in value.items()
        ]
    return type(value).__name__


def _hears_first(task: Any, waits: dict[int, int]) -> list[int]:
    """The tasks that share this one through asyncio.shield(), in the order they will
    run once it ends: the order of its callbacks, each closed over one's future."""
    callbacks = [callback for callback, _ in getattr(task, "_callbacks", None) or ()]
    cells = [c for cb in callbacks for c in getattr(cb, "__closure__", None) or ()]
    return [waits[i] for c in cells if (i := id(c.cell_contents)) in waits]


def _stack(coro: Any, seen: dict[int, int]) -> Any:
    frames = []
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "ag_frame", None)
        if frame is None:
            break
        local: Any = None
        if frame.f_code.co_filename.startswith(OURS):
            local = [
                # A deadline is what is left of it, whenever it was set.
                (k, _canon(v - WORLD.loop.now if k == "deadline" else v, seen))
                for k, v in frame.f_locals.items()
                if k != "self"
            ]
        frames.append((frame.f_code.co_qualname, frame.f_lasti, local))
        if isinstance(manager := frame.f_locals.get("self"), _ENTERED):
            coro = manager.gen  # an await inside one hides the generator it runs
        else:
            coro = getattr(coro, "cr_await", None) or getattr(coro, "ag_await", None)
    return frames


_ENTERED = contextlib._AsyncGeneratorContextManager
