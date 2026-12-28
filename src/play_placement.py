"""How a `-play` is parsed, gated, admitted, bounded and placed: the flag
grammar, the voice gate, the two bounds on the resolve — `ResolveSlot`'s deadline
on the WAIT for a guild's slot, and `slow_resolve_notice` saying so once a
request outlives the display threshold — and the per-guild registry whose lock
makes "check, then insert" atomic against `-clear`/`-stop`.
See docs/ARCHITECTURE.md#play-placement and #where-the-resolve-bound-is-taken.
"""

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final, Literal, Optional, Union
from collections.abc import AsyncGenerator, Callable, Coroutine

import discord
from discord.ext import commands

from opentelemetry import trace

from src import config
from src.musicplayer import MusicPlayer
from src.sources import (
    MAX_START_OFFSET_SECS,
    START_OFFSET_FORMATS,
    TIMESTAMP_ECHO_MAX,
    ParsedSource,
    parse_start_offset,
)
from src.util import (
    DASHES,
    ECHO_ROW_MAX,
    get_logger,
    PoolSlotUnavailable,
    cancel_task,
    channel_claim,
    join_task,
    notice_embed,
    record_span_error,
    safe_label,
    set_when_set,
    set_within,
    spawn_background,
)

log = get_logger(__name__)

# Bound on a -play's place section: the wait for the guild's lock plus one Redis
# round trip. The pool sets no socket_timeout, so this is the only bound on it.
# Above musicplayer._START_WRITE_TIMEOUT (5s), which a song start holds the queue
# mutex for against the same stall: equal bounds expire together, so a request that
# could have landed the moment the mutex freed reports a stall instead.
PLACE_TIMEOUT_SECS = 7.0


# ── The flag grammar ──────────────────────────────────────────────────────────

NOW_FLAG: Final[str] = "--now"
NEXT_FLAG: Final[str] = "--next"
TIMESTAMP_FLAG: Final[str] = "--timestamp"


class PlayMode(Enum):
    """Where a `-play` invocation puts its song. One field, so `now and next` is
    unrepresentable."""

    NORMAL = "normal"
    NOW = "now"
    NEXT = "next"


class Placement(Enum):
    """Where an enqueue puts its songs, and which confirmation says so. COLD_FRONT
    and NEXT both front-insert, but only a disconnected bot waking a persisted
    queue earns the resume notice."""

    TAIL = "tail"
    COLD_FRONT = "cold_front"
    NEXT = "next"


class ResolveMode(Enum):
    """Whether a resolve may stop at search metadata. FULL is for a head that has to
    be playable before it is used: an interjection stops the current song, and a cold
    start has nothing queued behind it. Every other placement is FLAT_OK; a lazy entry
    resolving at dequeue passes no mode. See docs/ARCHITECTURE.md#resolve-mode."""

    FLAT_OK = "flat_ok"
    FULL = "full"


def resolve_mode_for(placement: Placement) -> ResolveMode:
    """FULL for a cold start, because the bot joins a channel FOR that song: a head
    that cannot be extracted must fail before the join, not leave the bot parked in
    an empty channel until the idle timeout. FLAT_OK everywhere else. Enumerated
    rather than defaulted, so a Placement added later cannot inherit FLAT_OK in
    silence. See docs/ARCHITECTURE.md#resolve-mode."""
    if placement is Placement.COLD_FRONT:
        return ResolveMode.FULL
    return ResolveMode.FLAT_OK


# The PlayArgs field an option sets. Two options naming the same one are
# alternatives — `--now` and `--next` both decide the placement — which is what
# makes them mutually exclusive without a rule that names either.
type PlayOptionField = Literal["mode", "start_offset"]

# What an option's value parser returns: the value, or the sentence saying why
# the text is not one.
type OptionValue = PlayMode | int
type ValueReader = Callable[[str], tuple[Optional[OptionValue], Optional[str]]]


@dataclass(frozen=True, slots=True, kw_only=True)
class _PlayOption:
    """One option `-play` takes. `name` is the spelling every message and
    did-you-mean uses; `spellings` is what a user may type, `-ts` included.

    An option either stands for a `constant` or carries a value `read` parses,
    never both: `read` is what decides whether the next token is consumed.
    kw_only, because `name` and the spellings are adjacent and one reaches a
    user."""

    name: str
    spellings: tuple[str, ...]
    field: PlayOptionField
    constant: Optional[OptionValue] = None
    read: Optional[ValueReader] = None


def _read_start_offset(value: str) -> tuple[Optional[OptionValue], Optional[str]]:
    """`value` as seconds, or the sentence saying why it is not a time. safe_label
    for the reason timestamp_warning uses it: the echo sits in a code span a
    backtick would close, and the cap keeps a 2,000-char argument out of the
    embed."""
    if not value:
        return None, (
            f"⚠️ `{TIMESTAMP_FLAG}` needs a time after it, one of "
            f"{START_OFFSET_FORMATS}."
        )
    offset = parse_start_offset(value)
    shown = safe_label(value, TIMESTAMP_ECHO_MAX)
    if offset is None:
        return None, (
            f"⚠️ Couldn't read the timestamp `{shown}`. `{TIMESTAMP_FLAG}` "
            f"takes {START_OFFSET_FORMATS}."
        )
    if offset >= MAX_START_OFFSET_SECS:
        return None, (
            f"⚠️ `{shown}` is longer than a day — `{TIMESTAMP_FLAG}` starts a "
            f"song, not a broadcast."
        )
    return offset, None


_PLAY_OPTIONS: Final[tuple[_PlayOption, ...]] = (
    _PlayOption(
        name=NOW_FLAG, spellings=(NOW_FLAG,), field="mode", constant=PlayMode.NOW
    ),
    _PlayOption(
        name=NEXT_FLAG, spellings=(NEXT_FLAG,), field="mode", constant=PlayMode.NEXT
    ),
    # `-ts` is the short form, one dash like the command prefix; `--ts` is what
    # someone aiming between the two writes.
    _PlayOption(
        name=TIMESTAMP_FLAG,
        spellings=(TIMESTAMP_FLAG, "--ts", "-ts"),
        field="start_offset",
        read=_read_start_offset,
    ),
)

# Every spelling, and every stem a near-miss can name, resolved to its option.
# Both are built from the registry, so an option added or renamed there cannot
# leave a spelling unmatched or a stale did-you-mean behind.
_OPTIONS: Final[dict[str, _PlayOption]] = {
    spelling: option for option in _PLAY_OPTIONS for spelling in option.spellings
}
_OPTION_STEMS: Final[dict[str, _PlayOption]] = {
    spelling.lstrip("-"): option for spelling, option in _OPTIONS.items()
}

# Longest stem first, so `timestamp` is not consumed as `ts` + trailing text.
_NEAR_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    f"[{DASHES}]{{1,2}}({'|'.join(sorted(_OPTION_STEMS, key=len, reverse=True))})"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class PlayArgs:
    """`-play`'s argument, split into its leading options and the query. kw_only:
    `query`, `dash_typo` and `error` are adjacent strings and two are echoed into
    an embed.

    `dash_typo` names the flag a misspelt leading token meant, and `error` is a
    finished sentence for a malformed option — a typo, not a fault worth a
    traceback and a trace id. Either one means nothing is queued, and both come
    with PlayMode.NORMAL."""

    mode: PlayMode
    query: str
    start_offset: Optional[int] = None
    dash_typo: Optional[str] = None
    error: Optional[str] = None


def _refused(argument: str, error: str) -> PlayArgs:
    """A malformed option: the sentence to answer with, and nothing to queue."""
    return PlayArgs(mode=PlayMode.NORMAL, query=argument.strip(), error=error)


def _already_set(prior: _PlayOption, option: _PlayOption) -> str:
    """A leading option restating a decision the run already made. The same option
    twice is a repeat; two over one field are alternatives, and the sentence lists
    that field's options in registry order, so the rule reads the same whichever
    one was typed first."""
    if prior is option:
        return f"⚠️ `{option.name}` was given twice."
    names = [f"`{o.name}`" for o in _PLAY_OPTIONS if o.field == option.field]
    return f"⚠️ Only one of {' or '.join(names)} at a time."


def split_play_args(argument: str) -> PlayArgs:
    """Split the leading options off `-play`'s argument — at most one per field of
    `_PLAY_OPTIONS`, in any order.

    Only the leading run counts, so an option further along stays part of the
    search and of the origin `-remove` matches on. Inside the run a repeat, two
    options over one field, a missing value and a value that does not parse each
    set `error`. A leading token one dash off an option (`-now`, an autocorrected
    `—next`) sets `dash_typo`; the exact match runs first, since a real `--now`
    also fits the near-miss pattern. A bare `now`/`next` is a search (`-p next to
    me`). See docs/ARCHITECTURE.md#the-play-flag-grammar.

    Every branch below reads the registry, so an option added there is parsed,
    refused, suggested and documented without editing this function.

    Hand-parsed rather than a FlagConverter, whose grammar matches options
    anywhere in the line and would lift a `--ts` out of a search term.
    """
    values: dict[PlayOptionField, Optional[OptionValue]] = {}
    chosen: dict[PlayOptionField, _PlayOption] = {}
    # No strip on the tail at any step: `rest` never has one, and split() eats
    # the separator run while leaving the whitespace inside the query alone.
    rest = argument.strip()
    while rest:
        parts = rest.split(maxsplit=1)
        head = parts[0].lower()
        tail = parts[1] if len(parts) > 1 else ""
        option = _OPTIONS.get(head)
        if option is None:
            typo = _NEAR_FLAG_RE.fullmatch(head)
            if typo is None:
                break
            # The whole argument, unconsumed: nothing is queued, so what the run
            # had taken so far says nothing the did-you-mean needs.
            return PlayArgs(
                mode=PlayMode.NORMAL,
                query=argument.strip(),
                dash_typo=_OPTION_STEMS[typo.group(1)].name,
            )
        prior = chosen.get(option.field)
        if prior is not None:
            return _refused(argument, _already_set(prior, option))
        if option.read is None:
            values[option.field], rest = option.constant, tail
        else:
            # The reader owns the empty case too: only it knows what its value is.
            value_parts = tail.split(maxsplit=1)
            value = value_parts[0] if value_parts else ""
            rest = value_parts[1] if len(value_parts) > 1 else ""
            parsed, refusal = option.read(value)
            if refusal is not None:
                return _refused(argument, refusal)
            values[option.field] = parsed
        chosen[option.field] = option
    mode = values.get("mode")
    offset = values.get("start_offset")
    return PlayArgs(
        mode=mode if isinstance(mode, PlayMode) else PlayMode.NORMAL,
        query=rest,
        start_offset=offset if isinstance(offset, int) else None,
    )


# ── The voice gate ────────────────────────────────────────────────────────────


def play_takes_the_queue(
    ctx: commands.Context, voice_client: Optional[discord.VoiceClient]
) -> bool:
    """Whether this -play decides what a channel hears next (`--now` stops the
    song, `--next` takes the front) rather than appending, and so is gated on the
    same channel every other queue command is. Reads the PARSED argument:
    Command.prepare() parses before call_before_hooks. A paused client counts
    without checking for a current song — the gate cannot build a player."""
    if voice_client is None:
        return False
    if voice_client.is_paused():
        return True
    return split_play_args(str(ctx.kwargs.get("url", ""))).mode is not PlayMode.NORMAL


def check_voice_permissions(
    author: Union[discord.Member, discord.User],
    voice_client: Optional[discord.VoiceClient],
    command_name: str,
    *,
    queue_control: bool = False,
) -> Optional[str]:
    """Returns an error message if validation fails, None if OK. Plain -play is
    exempt from the same-channel rule (appending costs listeners elsewhere
    nothing); queue control is gated like -skip/-shuffle/-remove/-clear. -join is
    exempt while no human is in the bot's channel: the rule protects listeners."""
    if isinstance(author, discord.User):
        return f"You must be a member of this channel {author}"
    if not author.voice or not author.voice.channel:
        return f"You are not connected to a voice channel, you silly baka {author}"
    if voice_client is None or voice_client.channel == author.voice.channel:
        return None
    if command_name == "play" and not queue_control:
        return None
    if command_name == "join" and not any(
        not m.bot for m in voice_client.channel.members
    ):
        return None
    return f"Bot is already being used in channel {voice_client.channel}"


def voice_refusal(ctx: commands.Context, *, queue_control: bool) -> Optional[str]:
    """validate_commands' check, re-run once the resolve is over: the author can
    leave voice during a 99s extraction. queue_control is passed, not defaulted —
    defaulting re-enters plain -play's same-channel exemption, and a `--now` whose
    author walked to another channel would stop what the first one is hearing."""
    vc = ctx.voice_client
    return check_voice_permissions(
        ctx.author,
        vc if isinstance(vc, discord.VoiceClient) else None,
        ctx.command.name if ctx.command is not None else "",
        queue_control=queue_control,
    )


# ── The placement ─────────────────────────────────────────────────────────────


class PlaceVerdict(Enum):
    """What place() found when a request reached the lock. Every value but PLACE
    is reported to the author by the caller, after the lock is released."""

    PLACE = "place"
    SESSION_ENDED = "session_ended"
    CLEARED = "cleared"
    VOICE = "voice"


@dataclass(frozen=True, slots=True, kw_only=True)
class PlaceResult:
    """What the lock decided. `refusal` accompanies VOICE and only VOICE, and is
    the message that verdict is reported with."""

    verdict: PlaceVerdict
    refusal: str = ""

    @property
    def placed(self) -> bool:
        return self.verdict is PlaceVerdict.PLACE


class PlaceStalled(Exception):
    """PLACE_TIMEOUT_SECS elapsed waiting for the place lock or inside the put.
    `before_the_put` decides what the caller may claim: past the lock the put may
    already have appended to the deque."""

    def __init__(self, *, before_the_put: bool) -> None:
        super().__init__(f"place stalled after {PLACE_TIMEOUT_SECS}s")
        self.before_the_put = before_the_put


def live_voice_client(
    ctx: commands.Context, mp: MusicPlayer
) -> Optional[discord.VoiceClient]:
    """The voice client with a song live on it, playing or paused, else None. A
    narrowed Optional rather than a bool: VoiceProtocol carries neither is_playing
    nor is_paused, so the caller's `vc` would stay unnarrowed at every use."""
    vc = ctx.voice_client
    return (
        vc
        if isinstance(vc, discord.VoiceClient)
        and mp.current_song is not None
        and (vc.is_playing() or vc.is_paused())
        else None
    )


def place_stalled_notice(*, before_the_put: bool) -> discord.Embed:
    """What a stalled placement may claim. Waiting for the lock nothing was written
    and the song is honestly absent; inside the put the deque is appended before the
    mirror write, so the song may be queued and a "try again" would duplicate it."""
    if before_the_put:
        return notice_embed(
            "This server's queue is busy right now, so your song wasn't queued — "
            "try again in a moment.",
            discord.Color.red(),
        )
    return notice_embed(
        "This server's queue is busy right now, so your song may not have been "
        "queued — check `-queue` before trying again.",
        discord.Color.red(),
    )


class ResolveWaitExpired(PoolSlotUnavailable):
    """The resolve wait elapsed queueing for one of the guild's resolve slots,
    before any yt-dlp work began. Raised in place of a wait with no end: the
    caller renders it, so the request that never started says so. `wait_secs` is
    the bound that ran, which a setting changed mid-wait does not alter.

    PoolSlotUnavailable, so the extraction single-flight can tell this guild's
    exhausted budget from a failure of the extraction itself and re-elect."""

    def __init__(self, wait_secs: float) -> None:
        super().__init__(f"resolve slot never freed within {wait_secs}s")


class ResolveSlot:
    """One guild's resolve bound, entered per extraction, with a deadline on the
    WAIT alone — the extraction inside is deliberately unbounded. Stateless per
    entry, because one resolve can enter it more than once: the count lives in the
    semaphore, and each `async with` owns only its own acquire.
    See docs/ARCHITECTURE.md#a-resolve-that-has-to-wait."""

    __slots__ = ("_sem",)

    def __init__(self, sem: asyncio.Semaphore) -> None:
        self._sem = sem

    async def __aenter__(self) -> None:
        waited = time.monotonic()
        # Read once: the timeout, the log and the error all name the wait that ran.
        wait_secs = config.play_resolve_wait_secs()
        try:
            async with asyncio.timeout(wait_secs):
                await self._sem.acquire()
        except TimeoutError as e:
            # Nothing was acquired, and __aexit__ does not run for an __aenter__
            # that raised — so releasing here would hand out a permit the guild
            # never held and uncap the bound.
            span = trace.get_current_span()
            span.set_attribute("play.resolve_wait_expired", True)
            record_span_error(span, e)
            log.warning(f"Resolve slot never freed within {wait_secs}s")
            raise ResolveWaitExpired(wait_secs) from e
        trace.get_current_span().set_attribute(
            "play.resolve_wait_secs", round(time.monotonic() - waited, 3)
        )

    async def __aexit__(self, *_exc: Any) -> None:
        self._sem.release()


# The claim kind. A card and a notice are different kinds, so a channel showing
# one can still show the other: they describe different requests.
_NOTICE_CLAIM = "slow-resolve-notice"

# How often a notice that lost its channel asks for it again.
_NOTICE_RETRY_SECS = 1.0


@contextlib.asynccontextmanager
async def slow_resolve_notice(
    ctx: commands.Context,
    *,
    query: str,
    delay: Optional[float],
    debug_suffix: Optional[str] = None,
    request_settled: Optional[asyncio.Event] = None,
) -> AsyncGenerator[None]:
    """Say that `query` is still being looked up once it outlives `delay`, and
    take the message back when `request_settled` is set or the block exits,
    whichever comes first. `delay` is required, so every call site reads the
    server's slow-notice when it enters; None is off and arms nothing.

    ctx.channel.send, not ctx.send: MusicContext.send would adopt this as the Now
    Playing host, so deleting it would drag the live progress bar onto it.
    Bypassing it also skips debug-mode decoration, hence `debug_suffix`.
    See docs/ARCHITECTURE.md#a-resolve-that-has-to-wait."""
    if delay is None:
        yield
        return
    settled = asyncio.Event()

    async def _post() -> None:
        if await set_within(settled, delay):
            # Landed inside the delay, which is the common case: say nothing.
            return
        span = trace.get_current_span()
        while True:
            with channel_claim(_NOTICE_CLAIM, ctx.channel.id) as claimed:
                if claimed:
                    await _post_and_retract(span)
                    return
            # A sibling's notice holds the channel. This one names its own request,
            # so it posts once that one is taken back.
            span.set_attribute("play.slow_notice", "claimed_elsewhere")
            if await set_within(settled, _NOTICE_RETRY_SECS):
                return

    async def _post_and_retract(span: trace.Span) -> None:
        posted: Optional[discord.Message] = None
        try:
            embed = notice_embed(
                f"Still looking up **{safe_label(query, ECHO_ROW_MAX)}** for "
                f"{ctx.author.mention}…",
                discord.Color.orange(),
            )
            if debug_suffix:
                embed.set_footer(text=debug_suffix)
            try:
                posted = await ctx.channel.send(embed=embed)
            except discord.HTTPException as e:
                span.set_attribute("play.slow_notice", "send_failed")
                log.warning("slow resolve notice send failed", error=repr(e))
                return
            span.set_attribute("play.slow_notice", "shown")
            await settled.wait()
        finally:
            # The task that sent the notice takes it back, in its own finally:
            # a caller cancelled mid-send never learns the handle, and nothing
            # else knows the id. OSError and RuntimeError cover a connection
            # reset and a session closed at shutdown.
            if posted is not None:
                with contextlib.suppress(discord.HTTPException, OSError, RuntimeError):
                    await posted.delete()

    notice = asyncio.create_task(_post())
    relay = (
        asyncio.create_task(set_when_set(request_settled, settled))
        if request_settled
        else None
    )
    try:
        yield
    finally:
        settled.set()
        if relay is not None:
            relay.cancel()
        # A cancellation aimed at this coroutine is re-raised, never swallowed:
        # a command that returns normally from its own cancellation stalls the
        # shutdown gather that cancelled it.
        await join_task(notice)


@dataclass(slots=True, eq=False)
class PlayRequest:
    """One -play between dispatch and reply. `mp` and `generation` are the world at
    dispatch, which place() checks for a retired player and a bumped generation;
    `dropped_by` names the command that failed that check. eq=False: the registry
    holds requests by identity."""

    ctx: commands.Context
    guild_id: int
    query: str
    mp: MusicPlayer
    generation: int
    mode: PlayMode
    # Read at dispatch and carried, not re-derived: place() re-runs the voice check
    # after the resolve, where a -pause landing in between would change the answer.
    queue_control: bool = False
    dropped_by: str = ""
    # Set by a drop (with `dropped_by`, or by retire_player) and as place() returns.
    # Either way the request's card or notice has nothing left to say, so it comes
    # down now rather than when the command does: a drop is read only after the
    # resolve, and the reply after the put can outlast the delay either one waits.
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    # Set under the place lock once its checks pass, before the put, and cleared if
    # the put raises. A placed request is past the point any command can drop it,
    # but it stays in the registry until its reply is sent.
    placed: bool = False
    # The dispatch-time parse of `query`, set as soon as -play has it. `-remove`
    # matches an in-flight request on this rather than parsing the query again,
    # and a request still before its parse matches on what was typed alone.
    # See docs/ARCHITECTURE.md#source-identity.
    source: Optional[ParsedSource] = None


class _GuildPlays:
    """A guild's -play requests in flight, the lock their placements take, and the
    cold-start join they share."""

    __slots__ = ("lock", "inflight", "join", "resolves")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        # Arrival order — the drop reports read it back as sent order. Capped at
        # the in-flight maximum, so a retire's linear removal is bounded.
        self.inflight: list[PlayRequest] = []
        self.join: Optional[asyncio.Task[Any]] = None
        # The in-flight maximum bounds what this guild holds in memory; this bounds
        # what it holds of the shared yt-dlp pool. Requests wait rather than being
        # refused. Read at construction: a built semaphore cannot be resized, so a
        # change applies once this guild goes idle and is rebuilt.
        self.resolves = asyncio.Semaphore(config.play_resolve_concurrency())

    def idle(self) -> bool:
        return not self.inflight and self.join is None


def play_key(ctx: commands.Context) -> int:
    """The guild whose place lock this request takes. validate_commands refuses a
    DM before any body runs, so the fallback only keeps the key an int."""
    return ctx.guild.id if ctx.guild else 0


class PlayRegistry:
    """Every guild's in-flight `-play` requests and the place lock its insertions
    take; one per cog. Per-guild state is created on the first request and dropped
    when the guild goes idle."""

    def __init__(self) -> None:
        self._guilds: dict[int, _GuildPlays] = {}

    def register(
        self, ctx: commands.Context, *, query: str, mp: MusicPlayer, mode: PlayMode
    ) -> PlayRequest:
        """Admit a -play to the guild's in-flight set, or decline it past the
        in-flight maximum. Synchronous from the cap check to the insert, so two
        dispatches in one tick cannot both pass."""
        span = trace.get_current_span()
        key = play_key(ctx)
        plays = self._guilds.get(key)
        if plays is None:
            plays = self._guilds[key] = _GuildPlays()
        # Recorded before the cap check: a declined request carries the count it
        # would have joined, and the span is the only place declines are counted.
        span.set_attribute("play.inflight", len(plays.inflight) + 1)
        cap = config.play_inflight_max()
        if len(plays.inflight) >= cap:
            span.set_attribute("play.declined", True)
            raise commands.MaxConcurrencyReached(cap, commands.BucketType.guild)
        req = PlayRequest(
            ctx=ctx,
            guild_id=key,
            query=query,
            mp=mp,
            generation=mp.queue.generation,
            mode=mode,
            queue_control=mode is not PlayMode.NORMAL
            or (
                isinstance(ctx.voice_client, discord.VoiceClient)
                and ctx.voice_client.is_paused()
            ),
        )
        plays.inflight.append(req)
        return req

    def retire(self, req: PlayRequest) -> None:
        plays = self._guilds.get(req.guild_id)
        if plays is None:
            return
        with contextlib.suppress(ValueError):
            plays.inflight.remove(req)
        if plays.idle():
            self._guilds.pop(req.guild_id, None)

    def resolve_slot(self, req: PlayRequest) -> ResolveSlot:
        """The guild's bound on how many of its requests hold a yt-dlp worker, with
        the deadline on queueing for it. A fresh wrapper per call: it holds the
        semaphore alone, and every acquire is owned by its own `async with`."""
        return ResolveSlot(self._guilds[req.guild_id].resolves)

    def sibling_placed(self, req: PlayRequest) -> bool:
        """Whether another of this guild's in-flight -plays has already landed — what
        the cold-start resume notice's "previous session" wording depends on."""
        plays = self._guilds.get(req.guild_id)
        if plays is None:
            return False
        return any(other is not req and other.placed for other in plays.inflight)

    def join_in_flight(self, guild_id: int) -> bool:
        """Whether a cold-start join is running for this guild right now."""
        plays = self._guilds.get(guild_id)
        return plays is not None and plays.join is not None

    @contextlib.asynccontextmanager
    async def between_puts(self, guild_id: int) -> AsyncGenerator[None]:
        """Hold the guild's place lock, so no request is between its checks and
        its put: a placed request's songs are in the queue, and every other one is
        still resolving, where scan() reads it. Given up past PLACE_TIMEOUT_SECS,
        the bound the put it waits on runs under, as retire_player gives up."""
        deadline = asyncio.get_running_loop().time() + PLACE_TIMEOUT_SECS
        while (plays := self._guilds.get(guild_id)) is not None:
            try:
                async with asyncio.timeout_at(deadline):
                    await plays.lock.acquire()
            except TimeoutError:
                break
            try:
                # A guild that went idle during the wait has a new entry, whose
                # lock is the one a newer request places under.
                if self._guilds.get(guild_id) is plays:
                    yield
                    return
            finally:
                plays.lock.release()
        yield

    async def retire_player(self, guild_id: int, mp: MusicPlayer) -> None:
        """Mark a player retired without landing mid-placement: the put writes the
        deque and then the mirror, and a flag set between the two leaves the song
        in one leg only. Taken under the place lock, so a put in progress finishes
        and every later request finds the player retired. Retired anyway once the
        put's own bound expires — a stalled Redis must not hold a teardown."""
        plays = self._guilds.get(guild_id)
        if plays is None:
            mp.mark_retired()
            return
        try:
            async with asyncio.timeout(PLACE_TIMEOUT_SECS), plays.lock:
                mp.mark_retired()
        except TimeoutError:
            mp.mark_retired()
        # place() refuses every unplaced request on a retired player.
        for req in plays.inflight:
            if req.mp is mp and not req.placed:
                req.settled.set()

    def scan(
        self,
        guild_id: int,
        matches: Callable[[PlayRequest], bool] = lambda _r: True,
    ) -> list[PlayRequest]:
        """The guild's resolving requests, READ and left alone — `-remove` scores
        them before it knows which tier it removes at, and a request it decides
        against must keep resolving. Synchronous, like inflight(), so the two see
        one state of the world."""
        plays = self._guilds.get(guild_id)
        if plays is None:
            return []
        return [r for r in plays.inflight if not r.placed and matches(r)]

    def inflight(
        self,
        guild_id: int,
        by: str,
        matches: Callable[[PlayRequest], bool] = lambda _r: True,
    ) -> list[PlayRequest]:
        """The guild's resolving -play requests, each stamped with the command that
        failed its placement; the stamp is itself a verdict in place(). Synchronous,
        so no request can place between the caller's act and this."""
        plays = self._guilds.get(guild_id)
        if plays is None:
            return []
        # Not the ones that already placed: retire() runs in play()'s finally, so a
        # request whose song is in the queue is still listed here.
        dropped = [r for r in plays.inflight if not r.placed and matches(r)]
        for req in dropped:
            req.dropped_by = by
            req.settled.set()
        return dropped

    def cold_join(
        self,
        req: PlayRequest,
        *,
        joiner: Callable[[], Coroutine[Any, Any, Any]],
        tracked: set[asyncio.Task[Any]],
    ) -> tuple[asyncio.Task[Any], bool]:
        """The guild's one cold-start join, and whether THIS request created it: the
        first request to find no voice client spawns it, later ones get the same
        task (awaited through asyncio.shield, so one waiter's cancellation stays its
        own). join() reports failure on the creator's context only."""
        plays = self._guilds[req.guild_id]
        # cancelling(): a creator that failed alone cancelled its join, but the task
        # settles on a later tick; nobody may be handed a join about to raise.
        if plays.join is None or plays.join.cancelling():
            task = spawn_background(joiner(), tracked)
            plays.join = task

            def _done(_: asyncio.Task[Any]) -> None:
                if plays.join is task:
                    plays.join = None
                if plays.idle() and self._guilds.get(req.guild_id) is plays:
                    self._guilds.pop(req.guild_id)

            task.add_done_callback(_done)
            return task, True
        return plays.join, False

    async def cancel_join(self, guild_id: int) -> None:
        """Cancel the guild's in-flight cold join, so a teardown cannot leave one
        running behind it. A surviving connector sends op 4 naming the channel the
        teardown just cleared, and its own timeout then pops the guild's voice
        client by id alone — which by then may be a NEWER, connected one.
        See docs/ARCHITECTURE.md#voice-teardown.

        Never cancels the calling task, so a teardown that runs on the join's own
        task finishes. Await it directly: inside asyncio.gather, current_task() is
        the gather's child and the guard sees a stranger.
        """
        plays = self._guilds.get(guild_id)
        join = plays.join if plays is not None else None
        if join is not None and join is not asyncio.current_task():
            await cancel_task(join)

    @contextlib.asynccontextmanager
    async def place(self, req: PlayRequest) -> AsyncGenerator[PlaceResult]:
        """The guild's place lock, with the checks a resolved request passes before
        it may insert: ① the player was retired, ② clear() bumped the generation,
        ③ a command stamped `dropped_by`, ④ the author's voice state, re-read after
        the resolve. The body must be the put alone — no Discord call, no resolve, no
        rendering — and the caller reports every verdict after the block, catching
        PlaceStalled around it. See docs/ARCHITECTURE.md#play-placement."""
        plays = self._guilds[req.guild_id]
        span = trace.get_current_span()
        waited = time.monotonic()
        acquired = False
        try:
            async with asyncio.timeout(PLACE_TIMEOUT_SECS) as bound, plays.lock:
                acquired = True
                span.set_attribute(
                    "play.place_wait_secs", round(time.monotonic() - waited, 3)
                )
                if req.mp.retired:
                    span.set_attribute("play.verdict", PlaceVerdict.SESSION_ENDED.value)
                    span.set_attribute("play.dropped_by", req.dropped_by or "session")
                    yield PlaceResult(verdict=PlaceVerdict.SESSION_ENDED)
                    return
                if req.mp.queue.generation != req.generation:
                    span.set_attribute("play.verdict", PlaceVerdict.CLEARED.value)
                    span.set_attribute("play.dropped_by", req.dropped_by or "clear")
                    yield PlaceResult(verdict=PlaceVerdict.CLEARED)
                    return
                if req.dropped_by:
                    # Stamped by a command that had nothing to retire or bump (-stop
                    # before the join lands), so the stamp has to BE an invalidation.
                    span.set_attribute("play.verdict", PlaceVerdict.SESSION_ENDED.value)
                    span.set_attribute("play.dropped_by", req.dropped_by)
                    yield PlaceResult(verdict=PlaceVerdict.SESSION_ENDED)
                    return
                # The dispatch-time reading, carried on the request: this answers
                # exactly what play_takes_the_queue answered when it was admitted.
                refusal = voice_refusal(req.ctx, queue_control=req.queue_control)
                if refusal is not None:
                    # dropped_by names a COMMAND, and no command did this — the
                    # verdict is what a "did not place" query has to read.
                    span.set_attribute("play.verdict", PlaceVerdict.VOICE.value)
                    yield PlaceResult(verdict=PlaceVerdict.VOICE, refusal=refusal)
                    return
                span.set_attribute("play.verdict", PlaceVerdict.PLACE.value)
                # Before the put: a command arriving while it runs waits behind it
                # (-remove on this lock, the rest on the queue mutex) and acts on
                # what it inserted, so it must neither stamp this request nor
                # report it stopped. A put that raised or was cut short gives the
                # request back.
                req.placed = True
                try:
                    yield PlaceResult(verdict=PlaceVerdict.PLACE)
                except BaseException:
                    req.placed = False
                    raise
        except TimeoutError as e:
            if not bound.expired():
                # Someone else's deadline (an inner wait_for). Reporting it as a
                # stalled queue would name the wrong subsystem and swallow the error.
                raise
            # The only record a stall leaves — both callers turn PlaceStalled into a
            # notice. Re-read here: the attribute above is set INSIDE the lock.
            span.set_attribute("play.verdict", "stalled")
            span.set_attribute(
                "play.place_wait_secs", round(time.monotonic() - waited, 3)
            )
            record_span_error(span, e)
            log.warning(f"Place stalled after {PLACE_TIMEOUT_SECS}s: {req.query}")
            raise PlaceStalled(before_the_put=not acquired) from e
        finally:
            # Placed, refused or stalled, everything after this is the reply.
            req.settled.set()
