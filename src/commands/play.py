"""`-play` — queue a song or playlist, joining the author's channel if needed."""

import asyncio
import contextlib
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Optional, Union

import discord
from discord.ext import commands

from opentelemetry import trace

from src.queue_item import QueueObject
from src.musicplayer import MusicPlayer
from src.play_placement import (
    PlaceResult,
    PlaceStalled,
    PlaceVerdict,
    ResolveWaitExpired,
    resolve_mode_for,
    slow_resolve_notice,
    Placement,
    PlayArgs,
    PlayMode,
    PlayRequest,
    split_play_args,
)
from src.musicplayer import RESTORE_WAIT_SECS
from src.recovery import abandon_cold_start, join_succeeded
from src.short_links import resolve_input
from src.sources import (
    SoundcloudSource,
    SpotifySource,
    YTSource,
    timestamp_warning,
    unquote_argument,
)
from src.util import (
    background_typing,
    get_logger,
    notice_embed,
)
from src.commands._common import echo
from src.queue_progress import EnqueueProgress, enqueue_progress, is_collection

# Stage functions resolve through the module per call: the test seam is the name
# on play_pipeline, which a from-import would bind here at import time.
from src import play_pipeline
from src.play_pipeline import (
    ResolvedPlaylist,
    past_end_refusal,
    start_offset_refusal,
)

log = get_logger(__name__)


class InterjectionFailed(Exception):
    """A failure on the interjection branch. `-play` and `-play --now` are one
    command with two failure titles, and only the body knows which branch it took;
    the cog's wrapper reads this to pick the wording and renders the cause."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


if TYPE_CHECKING:
    # A runtime import would close the cycle: musicbot imports this module.
    from src.musicbot import MusicBot


async def run(
    ctx: commands.Context,
    url: str,
    *,
    cog: MusicBot,
    force_mode: Optional[PlayMode] = None,
) -> None:
    """`-play` — split the leading options off, then resolve, join if needed, queue.
    Takes the cog: the cold path runs -join through discord.py and tears the player
    down when that join produces no usable client. `force_mode` is the placement a
    dedicated spelling pins, overriding whatever the argument asked for."""
    # Consume-rest, so a multi-word search arrives whole — it is what -remove
    # matches on. The strip covers callers that bypass discord.py's parser.
    args = split_play_args(url.strip())
    if force_mode is not None:
        args = replace(args, mode=force_mode)
    # The player is bound here, not after the resolve: every failure path hands
    # this exact one to abandon_cold_start. The query is unquoted to match what
    # _run_placed stores as the entry's origin, which is what -remove matches on.
    req = cog._plays.register(
        ctx,
        query=unquote_argument(args.query),
        mp=cog.get_mp(ctx),
        mode=args.mode,
    )
    try:
        await _run_placed(ctx, args, req, cog=cog)
    except PlaceStalled as stall:
        # The interject route only: _resolve_and_place reports its own, and
        # there is no gate hold to unwind here and nothing to abandon.
        await ctx.send(embed=_place_stalled_notice(before_the_put=stall.before_the_put))
    except ResolveWaitExpired:
        # Reported here rather than at the resolve: the cold path's handler around
        # queue_source unwinds a join, and reporting a full pool as a failed join
        # would name the wrong subsystem.
        await ctx.send(embed=_resolve_wait_notice())
    finally:
        cog._plays.retire(req)


async def run_now(ctx: commands.Context, url: str, *, cog: MusicBot) -> None:
    """`-playnow` — the same request as `-play --now`, kept as its own command.

    The argument goes through the same grammar and the placement is then forced,
    so a flag a user spells here anyway (`-playnow --next x`) is not searched for
    as text and a `--timestamp` beside it still lands. One entry point behind both
    spellings, so the grammar, the admission and the confirmation cannot fork.
    """
    await run(ctx, url, cog=cog, force_mode=PlayMode.NOW)


async def run_next(ctx: commands.Context, url: str, *, cog: MusicBot) -> None:
    """`-playnext` — the same request as `-play --next`, kept as its own command.

    The `--now` sibling's reasoning, one flag over: the argument is parsed and the
    placement forced, so neither a misspelt placement nor a `--timestamp` is lost.
    """
    await run(ctx, url, cog=cog, force_mode=PlayMode.NEXT)


async def _refuse(
    ctx: commands.Context, text: str, reason: str, *, color: discord.Color
) -> None:
    """Answer a request that queues nothing, and record WHY on the span. Without
    the stamp a refused -play leaves no trace at all — it logs nothing, and the
    embed is the only evidence it ever ran."""
    trace.get_current_span().set_attribute("play.refused", reason)
    await ctx.send(embed=notice_embed(text, color))


async def _run_placed(
    ctx: commands.Context, args: PlayArgs, req: PlayRequest, *, cog: MusicBot
) -> None:
    """The body behind -play, taking the argument already split and the request
    the registry admitted."""
    span = trace.get_current_span()
    span.set_attribute("play.mode", args.mode.value)
    # A `--timestamp` changes where the song starts and what the archive records,
    # and leaves `play.mode` at "normal" — so without this the span cannot tell an
    # offset play from an ordinary one, and neither can anyone reading a trace.
    if args.start_offset is not None:
        span.set_attribute("play.start_offset", args.start_offset)
    # ONE rebind, so every `origin=url` below is the query with the flag off: a
    # leaked flag persists a user_input -remove cannot match. read_rest hands the
    # quotes through, so a quoted origin would need a literal match.
    url = unquote_argument(args.query)
    async with background_typing(ctx):
        if args.dash_typo is not None:
            await _refuse(
                ctx,
                f"Did you mean `{args.dash_typo}`? Options take two dashes.",
                "dash_typo",
                color=discord.Color.orange(),
            )
            return
        if args.error is not None:
            await _refuse(ctx, args.error, "bad_option", color=discord.Color.red())
            return
        if not url:
            # The command's own `usage=`, which is what -help renders, so the two
            # cannot drift. Composed as cog_command_error composes its twin.
            cmd = ctx.command
            usage = f"`{ctx.prefix}{cmd.name} {cmd.signature}`" if cmd else ""
            await _refuse(
                ctx,
                "Missing argument: `url`." + (f" Usage: {usage}" if usage else ""),
                "no_query",
                color=discord.Color.red(),
            )
            return

        # The player the registry admitted this request against, so every
        # failure path below tears down the one abandon_cold_start was given.
        mp = req.mp
        vc = ctx.voice_client
        # A narrowed Optional: VoiceProtocol carries neither is_playing nor
        # is_paused, so a bool would leave vc unnarrowed at both use sites.
        live_vc = (
            vc
            if isinstance(vc, discord.VoiceClient)
            and mp.current_song is not None
            and (vc.is_playing() or vc.is_paused())
            else None
        )
        # Decided BEFORE the resolve, which is where whether a song is live
        # can change.
        if live_vc is not None:
            if args.mode is PlayMode.NOW:
                return await _interject(ctx, url, mp, live_vc, req, cog=cog, args=args)
            if live_vc.is_paused() and args.mode is not PlayMode.NEXT:
                # Paused -> interject: appending would bury the request behind
                # a paused song. The interrupted song returns PLAYING. `--next`
                # is excluded — it is next either way.
                return await _interject(
                    ctx,
                    url,
                    mp,
                    live_vc,
                    req,
                    cog=cog,
                    args=args,
                    resume_paused=False,
                    require_paused=True,
                )

        source = await resolve_input(url, redis=cog.redis)
        # Before the resolve: -remove reads it off the in-flight request and never
        # parses `query` itself.
        req.source = source
        # Before the join below, not after the resolve: a refusal that has already
        # pulled the bot into a channel has to tear that back down.
        if args.start_offset is not None:
            refusal = start_offset_refusal(source)
            if refusal is not None:
                await _refuse(
                    ctx, refusal, "offset_collection", color=discord.Color.red()
                )
                return

        notice = await _resolve_and_place(ctx, args, req, mp, source, url, cog=cog)
        if notice is not None:
            await ctx.send(embed=notice)


async def _resolve_and_place(
    ctx: commands.Context,
    args: PlayArgs,
    req: PlayRequest,
    mp: MusicPlayer,
    source: Union[SpotifySource, YTSource, SoundcloudSource],
    url: str,
    *,
    cog: MusicBot,
) -> Optional[discord.Embed]:
    """Resolve, then insert under the place lock. Returns the notice for a
    request that did not insert, or None. Returned rather than sent: on the cold
    path a teardown decision (abandon_cold_start reads the hold count) must not
    be followed by an await before the gate hold is released."""
    qobj: Union[QueueObject, ResolvedPlaylist]
    async with contextlib.AsyncExitStack() as stack:
        # Entered before the gate hold so it unwinds AFTER it: taking either of
        # these back awaits a Discord call, and an await between the teardown
        # decision and the hold release is exactly what this path may not have.
        progress: Optional[EnqueueProgress] = None
        if is_collection(source):
            delay = cog.guild_settings.queue_progress_delay_secs(req.guild_id)
            progress = await stack.enter_async_context(
                enqueue_progress(
                    ctx,
                    source,
                    delay=delay,
                    placement_note=_placement_note(args.mode),
                    debug_suffix=cog.debug_suffix(ctx),
                    request_settled=req.settled,
                )
            )
        else:
            delay = cog.guild_settings.slow_notice_secs(req.guild_id)
            await stack.enter_async_context(
                slow_resolve_notice(
                    ctx,
                    delay=delay,
                    query=req.query,
                    debug_suffix=cog.debug_suffix(ctx),
                    request_settled=req.settled,
                )
            )
        # The cold-start gate hold lives on its own stack, so the path that PLACES
        # can release it the moment the put lands rather than holding the first note
        # behind a confirmation embed. aclose() is idempotent — an already-unwound
        # stack unwinds nothing — so every other exit still releases through the
        # outer stack exactly as it did.
        hold = await stack.enter_async_context(contextlib.AsyncExitStack())
        # Not connected: this song goes ahead of any queue restored from Redis. A
        # running join counts as cold — discord.py registers the client BEFORE
        # the handshake completes.
        in_flight_join = cog._plays.join_in_flight(req.guild_id)
        cold_start = not ctx.voice_client or in_flight_join
        if cold_start:
            placement = Placement.COLD_FRONT
        elif args.mode is not PlayMode.NORMAL:
            # Both flags: `--now` reaches here only with nothing to interrupt,
            # and that state lasts the length of every resolve.
            placement = Placement.NEXT
        else:
            placement = Placement.TAIL
        # The message's snowflake time, so the wait covers gateway delivery.
        # The depth is minted at the insert, under the place lock.
        queued_at = ctx.message.created_at.timestamp()
        resolve_started = time.monotonic()
        if cold_start:
            # Held across the join, which opens the gate the moment the
            # handshake lands. Released at the insert on the placed path, and
            # with the stack on every other.
            await hold.enter_async_context(mp.defer_playback())
            # One join per guild, concurrent with this resolve: voice
            # handshake and yt-dlp extraction have no data dependency.
            join, owns_join = cog._plays.cold_join(
                req,
                joiner=lambda: ctx.invoke(cog.join),
                tracked=cog._restore_tasks,
            )
            try:
                qobj = await play_pipeline.queue_source(
                    ctx,
                    source,
                    queued_at=queued_at,
                    queue_position=0,
                    origin=url,
                    mode=resolve_mode_for(placement),
                    on_progress=progress.update if progress else None,
                    pool_slot=cog._plays.resolve_slot(req),
                    start_offset=args.start_offset,
                    cog=cog,
                )
                # Stamped before the join wait below, so play.resolve_secs times
                # the extraction alone and not the voice handshake beside it.
                trace.get_current_span().set_attribute(
                    "play.resolve_secs",
                    round(time.monotonic() - resolve_started, 3),
                )
            except BaseException:
                # Alone on this cold start (the hold count is this command's), so
                # the join is cancelled first, before the teardown removes the
                # player it would rebuild. Another holder owns its own join.
                if mp.playback_holds == 1 and not join.done():
                    join.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await join
                # Full cleanup: cog_before_invoke already started a loop(), which
                # otherwise parks 300s on queue.get() with clear_connection()
                # unfired, and the next restart recovers a guild that stopped.
                await abandon_cold_start(cog, ctx, mp)
                raise
            join_started = time.monotonic()
            try:
                # The join task runs on the CREATOR's context, so a waiter's
                # trace has to say the join was somebody else's.
                if not owns_join:
                    trace.get_current_span().set_attribute("play.join_shared", True)
                await asyncio.shield(join)
            except asyncio.CancelledError:
                # A cancellation aimed at this command propagates. One that only
                # reached the join is a teardown's (cleanup's cancel_join), and
                # this command still owes its author a reply.
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            except Exception:
                pass
            trace.get_current_span().set_attribute(
                "play.join_wait_secs", round(time.monotonic() - join_started, 3)
            )
            if join.cancelled():
                # The teardown that cancelled the join already took the player
                # down, so there is nothing to abandon: only the drop to report,
                # naming the command that stamped it.
                trace.get_current_span().set_attribute(
                    "play.dropped_by", req.dropped_by or "session"
                )
                return cog._dropped_notice(
                    req, PlaceResult(verdict=PlaceVerdict.SESSION_ENDED)
                )
            # Inserting onto a join that produced no usable client hands the
            # loop a song it can only raise on.
            if not join_succeeded(ctx):
                # join() swallows its own error, so this span and this line are
                # the only record of the drop. Synchronous through the return.
                trace.get_current_span().set_attribute("play.dropped_by", "join_failed")
                log.warning(f"Cold-start join left no voice client: {url}")
                await abandon_cold_start(cog, ctx, mp)
                # The creator was told by join() itself. Returned, not sent: no
                # await may land between the teardown decision and the release.
                return None if owns_join else _join_failed_notice(url)
        else:
            qobj = await play_pipeline.queue_source(
                ctx,
                source,
                queued_at=queued_at,
                queue_position=0,
                origin=url,
                mode=resolve_mode_for(placement),
                on_progress=progress.update if progress else None,
                pool_slot=cog._plays.resolve_slot(req),
                start_offset=args.start_offset,
                cog=cog,
            )
            # The cold branch stamps its own above, before the join wait.
            trace.get_current_span().set_attribute(
                "play.resolve_secs",
                round(time.monotonic() - resolve_started, 3),
            )

        log.info(f"Voice client: {ctx.voice_client}")

        # Every placement waits: put_front LPUSHes the list restore_entries
        # replays in memory, and a put() before the replay lands ahead of entries
        # Redis lists behind it. Bounded — the pool sets no socket_timeout.
        if not await mp.wait_for_restore(timeout=RESTORE_WAIT_SECS):
            # Cold start ONLY: abandon_cold_start cancels tasks and
            # disconnects, which on a warm player stops the music mid-song.
            if cold_start:
                await abandon_cold_start(cog, ctx, mp)
                return _restore_unreachable_notice()
            return notice_embed(
                "Still loading this server's saved queue — try again in a moment.",
                discord.Color.orange(),
            )

        # The same order as the restore bail above: the cold start comes down
        # first, so the refusal is the last thing the channel sees.
        refusal = past_end_refusal(qobj, args.start_offset)
        if refusal is not None:
            trace.get_current_span().set_attribute("play.refused", "offset_past_end")
            if cold_start:
                await abandon_cold_start(cog, ctx, mp)
            return notice_embed(refusal, discord.Color.red())

        try:
            if isinstance(qobj, QueueObject):
                await play_pipeline.enqueue_single(
                    ctx,
                    qobj,
                    mp,
                    req,
                    placement=placement,
                    # None when the flag set the offset: the link's dead `t=`
                    # changed nothing, so naming it would be false.
                    warning=(
                        None
                        if args.start_offset is not None
                        else timestamp_warning(source)
                    ),
                    release_hold=hold.aclose,
                    cog=cog,
                )
            else:
                await play_pipeline.enqueue_playlist(
                    ctx,
                    source,
                    qobj,
                    mp,
                    req,
                    placement=placement,
                    queued_at=queued_at,
                    queue_position=0,
                    origin=url,
                    release_hold=hold.aclose,
                    cog=cog,
                )
        except PlaceStalled as stall:
            if cold_start and not _cold_start_left_something_playable(ctx, mp):
                await abandon_cold_start(cog, ctx, mp)
            return _place_stalled_notice(before_the_put=stall.before_the_put)
        if cold_start and not req.placed:
            # Refused at the lock, with the join already in the channel: tear
            # down like the other exits, unless a sibling or a restore left
            # something playable there.
            if not _cold_start_left_something_playable(ctx, mp):
                await abandon_cold_start(cog, ctx, mp)
            return None
    return None


def _placement_note(mode: PlayMode) -> str:
    """What the card says about where the songs will land. `--now` reaches
    _resolve_and_place only with nothing to interrupt, so both flags mean the
    same thing here."""
    return "" if mode is PlayMode.NORMAL else "Plays next once it's queued."


def _cold_start_left_something_playable(ctx: commands.Context, mp: MusicPlayer) -> bool:
    """Whether a cold start refused AFTER its join should leave the session up:
    with the connection up and the queue not empty, the songs are a sibling's
    or a restored queue's, and a teardown would disconnect a working session.
    Synchronous, so the caller decides before its gate release."""
    return join_succeeded(ctx) and mp.queue.display_size() > 0


def _join_failed_notice(query: str) -> discord.Embed:
    """A waiting request's own report of a failed cold-start join: join() reports
    only into the context of the request that created it."""
    return notice_embed(
        f"Couldn't join the voice channel, so your song wasn't queued: {echo(query)}",
        discord.Color.red(),
    )


def _restore_unreachable_notice() -> discord.Embed:
    """The cold-start restore read never landed, so nothing was inserted."""
    return notice_embed(
        "Couldn't reach this server's saved queue, so your song wasn't queued — "
        "try again in a moment.",
        discord.Color.red(),
    )


def _resolve_wait_notice() -> discord.Embed:
    """What a request that never reached yt-dlp may claim. It queued for a slot and
    gave up before any extraction began, so nothing was searched and nothing was
    queued — unlike a stalled place, "try again" here cannot duplicate a song."""
    return notice_embed(
        "This server has too many songs being looked up right now, so yours "
        "wasn't queued — try again in a moment.",
        discord.Color.red(),
    )


def _place_stalled_notice(*, before_the_put: bool) -> discord.Embed:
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


async def _interject(
    ctx: commands.Context,
    url: str,
    mp: MusicPlayer,
    vc: discord.VoiceClient,
    req: PlayRequest,
    *,
    cog: MusicBot,
    args: PlayArgs,
    resume_paused: bool = True,
    require_paused: bool = False,
) -> None:
    """Run the interjection branch, tagging anything it raises so the cog titles
    the embed for the branch the user asked for rather than the command they
    typed. Only the body knows which branch it took."""
    try:
        await play_pipeline.interject_flow(
            ctx,
            url,
            mp,
            vc,
            req,
            resume_paused=resume_paused,
            require_paused=require_paused,
            start_offset=args.start_offset,
            cog=cog,
        )
    except PlaceStalled, ResolveWaitExpired:
        # Neither is a failed interjection. run() reports a stall as a busy queue
        # and an expired slot wait as a full pool; wrapping either here would
        # title it "Failed to play song now" and render the class name, since
        # nothing reached yt-dlp and there is no cause to show.
        raise
    except Exception as e:
        raise InterjectionFailed(e) from e
