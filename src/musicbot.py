import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import (
    Any,
    Optional,
)
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

import discord
from discord.ext import commands

import redis.asyncio as aioredis

from src.config import (
    SPOTIFY_TEST_TRACK_ID,
    SpotifyStatus,
    spotify_enabled,
)
from src import debug as debug_mode
from src import settings as settings_registry
from src.commands import analytics as analytics_cmd
from src.commands import clear as clear_cmd
from src.commands import debug as debug_cmd
from src.commands import history as history_cmd
from src.commands import join as join_cmd
from src.commands import jump as jump_cmd
from src.commands import leaderboard as leaderboard_cmd
from src.commands import now as now_cmd
from src.commands import pause as pause_cmd
from src.commands import ping as ping_cmd
from src.commands import play as play_cmd
from src.commands import queue as queue_cmd
from src.commands import remove as remove_cmd
from src.commands import replay as replay_cmd
from src.commands import restart as restart_cmd
from src.commands import resume as resume_cmd
from src.commands import settings as settings_cmd
from src.commands import shuffle as shuffle_cmd
from src.commands import skip as skip_cmd
from src.commands import stop as stop_cmd
from src.commands import volume as volume_cmd
from src.commands.history import (
    HISTORY_MAX_LIMIT,
    HISTORY_MIN_LIMIT,
    HistoryFlags,
)
from src.play_pipeline import PlaylistInputError
from src.short_links import UnresolvedShortLinkError
from src.commands.analytics import AnalyticsFlags
from src.play_placement import (
    PlaceResult,
    PlaceVerdict,
    PlayRegistry,
    PlayRequest,
    check_voice_permissions,
    play_takes_the_queue,
)
from src.commands.leaderboard import LeaderboardFlags
from src.history_archive import (
    ArchiveReader,
)
from src.musicplayer import MusicPlayer
from src.sources import UnsupportedSpotifyLinkError
from src.spotify import (
    Spotify,
    SpotifyAuthError,
    SpotifyBusyError,
    SpotifyPlaylistForbiddenError,
    SpotifyPlaylistTooSlowError,
    SpotifyRateLimitError,
    SpotifyRequestError,
    SpotifyRowMismatchError,
)
from src.youtube import ExtractionError
from contextvars import Token

from opentelemetry import context as otel_context
from opentelemetry.context import Context
from opentelemetry import trace
from opentelemetry.trace import Span, StatusCode

from src.recovery import (
    VoiceWatchdog,
    discord_holds_voice_state,
    leave_voice,
    restore_guild,
)
from src.settings import GuildSettings
from src.telemetry import get_tracer
from src.util import (
    cancel_task,
    notice_embed,
    record_span_error,
    refund_cooldown,
    send_embed,
    spawn_background,
    trace_footer,
    get_logger,
)
from src.commands._common import echo

log = get_logger(__name__)
_tracer = get_tracer(__name__)


class SpotifyDisabledError(Exception):
    """A Spotify link was played while Spotify is unusable. Carries the
    SpotifyStatus; the message is user-facing, and `user_message` is the name
    _command_error renders without the class-name prefix."""

    def __init__(self, status: SpotifyStatus) -> None:
        self.status = status
        if status is SpotifyStatus.INVALID:
            message = (
                "Spotify links aren't available right now — this bot has Spotify "
                "credentials configured, but Spotify rejected them at startup "
                "(check SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET). "
                "Try a YouTube or SoundCloud link, or just search by name."
            )
        else:  # disabled (and any unexpected value — safest generic message)
            message = (
                "Spotify links aren't available on this bot — it was started without "
                "Spotify credentials (SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET). "
                "Try a YouTube or SoundCloud link, or just search by name."
            )
        super().__init__(message)

    @property
    def user_message(self) -> str:
        return str(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class ActiveCommand:
    """The bookkeeping cog_before_invoke opens and cog_after_invoke closes.
    `token` is what otel_context.attach() returned; `started` (monotonic) feeds
    the debug footer's elapsed time at each send."""

    span: Span
    token: Token[Context]
    started: float


class MusicBot(commands.Cog):
    """The music cog: command registration, one try/except per command, the
    per-guild player registry and the discord.py hooks."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # HACK: getattr() hides the dependency on MusicBotApp.redis from the type
        # checker (getattr returns Any), so renaming MusicBotApp.redis silently
        # degrades every guild to no-Redis. Fix: type `bot` as "MusicBotApp" under
        # TYPE_CHECKING, or a Protocol; history_archive below is the same HACK.
        self.redis: Optional[aioredis.Redis] = getattr(bot, "redis", None)
        # Present exactly when the archive is enabled (setup_hook builds it before
        # load_extension). ArchiveReader is all this class needs of it.
        self.history_archive: Optional[ArchiveReader] = getattr(
            bot, "history_archive", None
        )
        # None → a Spotify link raises SpotifyDisabledError; see _require_spotify.
        self.spotify: Optional[Spotify] = (
            Spotify(redis=self.redis) if spotify_enabled() else None
        )
        # Optimistic: cog_load probes the live API and downgrades to INVALID. Safe
        # because cog_load runs inside setup_hook, before any command can arrive.
        self.spotify_status: SpotifyStatus = (
            SpotifyStatus.ENABLED
            if self.spotify is not None
            else SpotifyStatus.DISABLED
        )
        self.mps: dict[int, MusicPlayer] = {}
        # id(ctx) → the in-flight command's span, otel token and start time.
        self._active_spans: dict[int, ActiveCommand] = {}
        self.voice_watchdog = VoiceWatchdog(self)
        self._restore_tasks: set[asyncio.Task] = set()
        # Per guild: the -play requests resolving, their place lock, and the
        # cold-start join they share. Created on demand, dropped once idle.
        self._plays = PlayRegistry()
        # Read directly by MusicContext.send and MusicPlayer. Not named `debug`:
        # that is the -debug command.
        self.debug_settings = debug_mode.DebugSettings()
        # Every guild's stored settings, and the one writer of guild:{id}:config.
        self.guild_settings = GuildSettings(self)
        # Every hydrate retry still running, each for the guilds its pass could
        # not read.
        self._hydrate_retries: set[asyncio.Task] = set()
        # Claimed by the first on_ready: the orphan sweep runs once per process.
        self._orphan_sweep_claimed = False

    @property
    def bot_settings(self) -> Optional[settings_registry.BotSettings]:
        """MusicBotApp's, built in setup_hook; None on a bot that never ran it."""
        found = getattr(self.bot, "bot_settings", None)
        return found if isinstance(found, settings_registry.BotSettings) else None

    async def cog_load(self) -> None:
        """Spawn the settings hydration and the Spotify credential probe.
        discord.py awaits this inside setup_hook, so nothing here blocks."""
        # A reloaded cog starts from DEBUG_MODE; the operator's session default
        # outlives it.
        if (bot_settings := self.bot_settings) is not None:
            bot_settings.reapply_debug_default(self.debug_settings)
        # At load, not only on toggles (see RuntimeSampler.apply); the hydration
        # re-syncs once the stored choices land.
        self.debug_settings.sync_sampler()
        spawn_background(self._hydrate_configs(), self._restore_tasks)
        if self.spotify is None:
            return
        spawn_background(self._validate_spotify_credentials(), self._restore_tasks)

    async def cog_unload(self) -> None:
        """Stop the sampler and the shared sessions, or a reload leaks them.
        Background tasks and settings loads go first: both can end in
        sync_sampler, so one in flight would restart the sampler after aclose().
        Every step is guarded individually — Cog._eject only logs a raise, so an
        early failure would silently skip the rest."""
        spotify = self.spotify

        async def _cancel_background() -> None:
            await asyncio.gather(*(cancel_task(t) for t in list(self._restore_tasks)))

        # Callables, not coroutines: a coroutine built up front and skipped by an
        # early exit is an un-awaited warning.
        steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = [
            ("background tasks", _cancel_background),
            ("settings loads", self.guild_settings.aclose),
            ("runtime sampler", self.debug_settings.aclose),
            ("prometheus session", debug_mode.close_prometheus_session),
        ]
        if spotify is not None:
            steps.append(("spotify session", spotify.aclose))
        for name, step in steps:
            try:
                await step()
            except Exception as e:
                log.warning(f"cog unload step failed ({name}): {e}")

    async def _validate_spotify_credentials(self) -> None:
        """Background credential probe. Only SpotifyAuthError marks Spotify
        invalid; network errors say nothing about validity."""
        spotify = self.spotify
        if spotify is None:  # narrowing; cog_load already checked
            return
        try:
            await asyncio.wait_for(
                spotify.validate(SPOTIFY_TEST_TRACK_ID), timeout=10.0
            )
            self.spotify_status = SpotifyStatus.ENABLED
            log.info("Spotify credentials validated — Spotify source enabled")
        except SpotifyAuthError as e:
            self.spotify_status = SpotifyStatus.INVALID
            log.error(
                f"Spotify rejected the configured credentials ({e}); Spotify links "
                "will be declined. Check SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET."
            )
        except Exception as e:
            log.warning(
                "Could not validate Spotify credentials at startup "
                f"({type(e).__name__}: {e}); leaving Spotify enabled — a genuine "
                "credential problem will surface on the first Spotify link."
            )

    def _require_spotify(self) -> Spotify:
        """The Spotify client, or SpotifyDisabledError when the feature is off or
        its credentials failed validation. Call at every Spotify dispatch."""
        if self.spotify is None or self.spotify_status is not SpotifyStatus.ENABLED:
            raise SpotifyDisabledError(self.spotify_status)
        return self.spotify

    def get_mp(self, ctx: commands.Context) -> MusicPlayer:
        """Return the guild's MusicPlayer, creating and starting one if absent."""
        assert ctx.guild is not None
        if ctx.guild.id in self.mps:
            mp = self.mps[ctx.guild.id]
            mp.set_context(ctx)
            return mp
        mp = MusicPlayer.from_context(self.bot, ctx, redis=self.redis)
        mp.start()
        self.mps[ctx.guild.id] = mp
        return mp

    @_tracer.start_as_current_span("bot.cleanup")
    async def cleanup(self, guild: discord.Guild) -> None:
        """Tear down the guild's MusicPlayer: cancel its tasks, disconnect, clear
        persisted connection state. Only the first concurrent caller proceeds."""
        # Before the pop, so the alone-disconnect timer cannot fire after cleanup.
        # Never cancels the caller — _countdown reaches here from its own task.
        self.voice_watchdog.cancel(guild.id)

        # Atomic pop: a concurrent caller gets None and returns.
        mp = self.mps.pop(guild.id, None)
        trace.get_current_span().set_attribute("discord.guild_id", str(guild.id))
        if mp is None:
            return
        # Before any await, so the loop's iteration end cannot land in the window.
        # Nothing else records this song: it left the queue at start, and
        # clear_connection() drops the parked copy.
        pending_history = mp.claim_current_song_for_history()
        await self._plays.retire_player(guild.id, mp)
        log.info("going to cleanup/disconnect")
        try:
            # The cold join first, and awaited on this task rather than inside the
            # gather: it is the one task that can put the bot BACK in the channel
            # after the disconnect below, and cancel_join's self-guard reads
            # current_task(), which in a gather child is the child.
            try:
                await self._plays.cancel_join(guild.id)
            except Exception as e:
                # The join runs a whole command; what it raises on the way out is
                # logged, so the disconnect and clear_connection() still run.
                self._log_teardown_error("cold join", e)
            # Cancel before disconnecting so the loop cannot start the next song
            # between voice_client.stop() and cancellation.
            teardown = {
                "prefetch": mp._prefetch_task,
                "progress": mp._progress_task,
                "heartbeat": mp._heartbeat_task,
                "pause debounce": mp._pause_debounce_task,
                "player": mp._player,
                "restore": mp._restore_task,
            }
            results = await asyncio.gather(
                *(cancel_task(t) for t in teardown.values()), return_exceptions=True
            )
            for name, result in zip(teardown, results):
                if isinstance(result, Exception):
                    self._log_teardown_error(name, result)
            # Tasks are down, so no tick can race this.
            await mp.retire_np_host_on_stop()
            if guild.voice_client:
                # Forced only while Discord still has the bot in a channel: below
                # `connected` an unforced disconnect skips the op-4 clear, and
                # VoiceClient.cleanup() then unregisters the only object that
                # could send it. docs/ARCHITECTURE.md#voice-teardown
                await leave_voice(
                    guild.voice_client, force=discord_holds_voice_state(guild)
                )
            if pending_history is not None:
                # After the disconnect: Redis IO ahead of it delays the silence
                # -stop asked for, unboundedly against a stalled host.
                await mp.history.add(pending_history)
            # After the disconnect, so this guild no longer registers as playing.
            await mp.update_activity(None)
            if mp.store is not None:
                # Intentional stop: on_ready must not recover this guild.
                await mp.store.clear_connection()
                await mp.store.refresh_ttl()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            record_span_error(trace.get_current_span(), e)
            log.error(f"cleanup error: {type(e).__name__}: {e}", exc_info=True)

    @staticmethod
    def _log_teardown_error(task: str, e: Exception) -> None:
        """A task cleanup() cancelled raised rather than stopping; the teardown
        carries on past it."""
        record_span_error(trace.get_current_span(), e)
        log.error(f"cleanup: {task} task raised {type(e).__name__}: {e}", exc_info=e)

    async def cog_before_invoke(self, ctx: commands.Context) -> None:
        """discord.py hook run before every command: binds log context, opens
        the per-command trace span, and persists the invoking text channel."""
        from structlog.contextvars import bind_contextvars

        bind_contextvars(
            guild_id=str(ctx.guild.id) if ctx.guild else "none",
            user_id=str(ctx.author.id),
            command=ctx.command.name if ctx.command else "unknown",
        )

        cmd_name = ctx.command.name if ctx.command else "unknown"
        span = _tracer.start_span(
            f"command.{cmd_name}",
            attributes={
                "discord.guild_id": str(ctx.guild.id) if ctx.guild else "",
                "discord.user_id": str(ctx.author.id),
            },
        )
        token = otel_context.attach(trace.set_span_in_context(span))
        self._active_spans[id(ctx)] = ActiveCommand(
            span=span, token=token, started=time.monotonic()
        )

        try:
            if ctx.guild is None:
                return
            # get_mp() CREATES a player, and re-homes an existing one to this
            # channel. A flagged command must do neither: it would act on a player
            # it just manufactured and leave a 300s gate timeout behind.
            if ctx.command is not None and ctx.command.extras.get("skips_player_setup"):
                return
            old_channel = (
                self.mps[ctx.guild.id].home_channel
                if ctx.guild.id in self.mps
                else None
            )
            mp = self.get_mp(ctx)
            if (
                isinstance(ctx.channel, discord.TextChannel)
                and old_channel != ctx.channel
                and mp.store is not None
                and ctx.guild is not None
            ):
                vc = ctx.guild.voice_client
                if isinstance(vc, discord.VoiceClient) and vc.channel is not None:
                    await mp.store.set_connection(vc.channel.id, ctx.channel.id)
        except Exception as e:
            # cog_after_invoke won't fire if cog_before_invoke raises — end span now.
            self._active_spans.pop(id(ctx))
            span.record_exception(e)
            span.set_status(StatusCode.ERROR, "before_invoke failed")
            span.end()
            otel_context.detach(token)
            raise

    async def cog_after_invoke(self, ctx: commands.Context) -> None:
        """discord.py hook run after every command: clears log context and
        closes the per-command trace span opened by cog_before_invoke."""
        from structlog.contextvars import clear_contextvars

        clear_contextvars()
        active = self._active_spans.pop(id(ctx), None)
        if active:
            active.span.end()
            otel_context.detach(active.token)

    @contextlib.asynccontextmanager
    async def traced_help(self, ctx: commands.Context) -> AsyncGenerator[None]:
        """The span cog_before_invoke would have opened, for the two help paths
        that bypass dispatch. Same key and bookkeeping as the cog hooks, so
        MusicContext.send finds it."""
        span = _tracer.start_span(
            "command.help",
            attributes={
                "discord.guild_id": str(ctx.guild.id) if ctx.guild else "",
                "discord.user_id": str(ctx.author.id),
            },
        )
        token = otel_context.attach(trace.set_span_in_context(span))
        self._active_spans[id(ctx)] = ActiveCommand(
            span=span, token=token, started=time.monotonic()
        )
        try:
            yield
        finally:
            active = self._active_spans.pop(id(ctx), None)
            if active is not None:
                active.span.end()
                otel_context.detach(active.token)

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        """Record the error on the active span and notify the user for errors
        raised before the command body (which produce no output of their own)."""
        # Peek, don't pop: cog_after_invoke ends the span.
        active = self._active_spans.get(id(ctx))
        if active:
            active.span.record_exception(error)
            active.span.set_status(StatusCode.ERROR, str(error))

        # validate_commands sends its own message before raising CommandError.
        if isinstance(error, commands.MissingRequiredArgument):
            cmd = ctx.command
            usage = f"`{ctx.prefix}{cmd.name} {cmd.signature}`" if cmd else ""
            await ctx.send(
                embed=notice_embed(
                    f"Missing argument: `{error.param.name}`."
                    + (f" Usage: {usage}" if usage else ""),
                    discord.Color.red(),
                )
            )
        elif isinstance(error, commands.FlagError):
            await ctx.send(
                embed=notice_embed(f"Invalid flags: {error}", discord.Color.red())
            )
        elif isinstance(error, commands.CommandOnCooldown):
            cmd = ctx.command.name if ctx.command else "command"
            await ctx.send(
                embed=notice_embed(
                    f"`{cmd}` is on cooldown — try again in {error.retry_after:.0f}s.",
                    discord.Color.orange(),
                )
            )
        elif isinstance(error, commands.MaxConcurrencyReached):
            cmd = ctx.command.name if ctx.command else "command"
            # number > 1 is -play's in-flight cap; the renders keep their one slot.
            text = (
                f"Too many `{cmd}` requests are still resolving in this server — "
                "try again in a moment."
                if error.number > 1
                else f"A `{cmd}` request is already running in this server."
            )
            await ctx.send(embed=notice_embed(text, discord.Color.orange()))

    async def validate_commands(self, ctx: commands.Context) -> None:
        """before_invoke hook: rejects the command with a user-facing message
        if the author isn't in a usable voice channel."""
        vc = ctx.voice_client
        voice_client = vc if isinstance(vc, discord.VoiceClient) else None
        command_name = ctx.command.name if ctx.command is not None else ""
        msg = check_voice_permissions(
            ctx.author,
            voice_client,
            command_name,
            queue_control=play_takes_the_queue(ctx, voice_client),
        )
        if msg:
            # prepare() charges a cooldown before this hook runs; a refusal is not a use.
            refund_cooldown(ctx)
            await ctx.send(embed=notice_embed(msg, discord.Color.red()))
            raise commands.CommandError(msg)

    async def _command_error(
        self,
        ctx: commands.Context,
        e: Exception,
        title: str = "Command failed",
        detail: Optional[str] = None,
    ) -> None:
        # Runs inside the command's `except`, so exc_info captures the live traceback.
        cmd = ctx.command.name if ctx.command else "command"
        log.error(f"{cmd} failed: {type(e).__name__}: {e}", exc_info=True)
        span = trace.get_current_span()
        record_span_error(span, e)  # full detail always goes to the span/logs
        # A caller-supplied detail wins: an infrastructure exception would publish
        # a DSN host or an operator runbook to the channel.
        if detail is None:
            if isinstance(
                e,
                (
                    ExtractionError,
                    PlaylistInputError,
                    SpotifyAuthError,
                    SpotifyBusyError,
                    SpotifyDisabledError,
                    SpotifyPlaylistForbiddenError,
                    SpotifyPlaylistTooSlowError,
                    SpotifyRateLimitError,
                    SpotifyRequestError,
                    SpotifyRowMismatchError,
                    UnresolvedShortLinkError,
                    UnsupportedSpotifyLinkError,
                ),
            ):
                # The user-safe line: yt-dlp's raw message carries bug-report
                # boilerplate, a rate-limit's names an endpoint.
                detail = e.user_message
            else:
                detail = f"**{type(e).__name__}:** {e}"
        await send_embed(
            ctx,
            title,
            detail,
            discord.Color.red(),
            footer=trace_footer(span),
        )

    async def _report_dropped(self, req: PlayRequest, verdict: PlaceResult) -> None:
        """Tell the author why a resolved request did not place. An ordinary
        command reply, so it carries the NP block like any other."""
        await req.ctx.send(embed=self._dropped_notice(req, verdict))

    def _dropped_notice(self, req: PlayRequest, verdict: PlaceResult) -> discord.Embed:
        """Why a request did not place, as the embed _report_dropped sends."""
        if verdict.verdict is PlaceVerdict.VOICE:
            text = verdict.refusal
        elif req.dropped_by:
            text = (
                f"Your play request was dropped — `-{req.dropped_by}` ran while "
                "it was resolving."
            )
        elif verdict.verdict is PlaceVerdict.CLEARED:
            text = (
                "Your play request was dropped — the queue was cleared while it "
                "was resolving."
            )
        else:
            text = (
                "Your play request was dropped — the session ended before your "
                "song could be queued."
            )
        # Which one: a user with three resolving requests gets three of these, and
        # the dropping command's own listing is not reachable from every path.
        text = f"{text}\n{echo(req.query)}"
        return notice_embed(text, discord.Color.red())

    @commands.command(
        name="play",
        aliases=["p", "sing"],
        brief="queue a song and start playing",
        usage="[--now|--next] <url|search>",
        help=(
            "Queues a song and starts playback. Takes a YouTube, Spotify or "
            "SoundCloud link \u2014 track, playlist or album, or a `spotify:` URI \u2014 "
            "a short link to either, or plain words to search YouTube with.\n\n"
            "Not connected? It joins your channel first; otherwise it's appended "
            "with an estimated start time. A link's `?t=` starts it at that offset, "
            "and a playlist link's `&index=` from that track.\n\n"
            "Options, before the song, any order:\n\n"
            "`--now` plays it immediately. The interrupted song returns from where it "
            "left off, paused if it was paused, unless it was nearly over. Interrupt "
            "again and the parked songs unwind most recent first.\n\n"
            "`--next` queues it at the front instead, interrupting nothing. Both take "
            "a playlist or album in full, so with `--now` the interrupted song returns "
            "after the last track; `-remove <the link>` undoes it all."
            "\n\n"
            "`--timestamp 1:32` (or `-ts`) starts the song partway in whatever the "
            "link, beating its `?t=`. Also takes `2:04:30`, `90`, `90s`, "
            "`2h30m15s`. Past the end, nothing is queued."
        ),
        extras={
            "category": "Playback",
            "examples": [
                "-play never gonna give you up",
                "-p --now never gonna give you up",
                "-p --next https://youtu.be/dQw4w9WgXcQ",
                "-play --timestamp 1:32 never gonna give you up",
                "-p --now -ts 43 https://youtu.be/dQw4w9WgXcQ",
                "-play https://youtu.be/dQw4w9WgXcQ?t=43",
                "-play https://www.youtube.com/playlist?list=PLabc&index=4",
                "-play https://open.spotify.com/playlist/3cEYpjA9oz9GiPac4AsH4n",
                "-play https://open.spotify.com/album/6WgSCcRfaXuBVfM2TpV0Kl",
                "-p https://soundcloud.com/artist/track",
            ],
            "note": (
                "A large playlist or Mix can take from 30 seconds to two minutes to "
                "read, and shows a live card while it does. Requests sent meanwhile "
                "are looked up alongside it and land as each one is ready — a "
                "`--now` sent behind a long playlist interrupts as soon as its own "
                "song resolves. `-remove <the link>` cancels one still being read; "
                "`-clear` and `-stop` drop every request still being looked up."
            ),
        },
    )
    # Not max_concurrency: the decorator acquires before the argument is parsed.
    # The inflight cap is raised inside the body, before its except, so it reaches
    # cog_command_error rather than rendering as "Failed to queue song".
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.play")
    async def play(self, ctx: commands.Context, *, url: str) -> None:
        try:
            await play_cmd.run(ctx, url, cog=self)
        except commands.MaxConcurrencyReached:
            # PlayRegistry.register's refusal past PLAY_INFLIGHT_MAX, raised by
            # hand inside the body. cog_command_error owns the wording; an embed
            # here would fork it.
            raise
        except play_cmd.InterjectionFailed as e:
            # The branch the user asked for, not the command they typed.
            await self._command_error(ctx, e.cause, title="Failed to play song now")
        except Exception as e:
            await self._command_error(ctx, e, title="Failed to queue song")

    @commands.command(
        name="playnow",
        aliases=["pn"],
        brief="play a song immediately, resuming the current one after",
        usage="<url|search>",
        help=(
            "Interrupts whatever is playing so your song starts right now. The "
            "interrupted song is not lost — it comes back from the exact position "
            "it left off at, and if it was paused it returns paused.\n\n"
            "The same request as `-play --now`, kept as its own command. Takes the "
            "same input as `-play`, `--timestamp` included. If nothing is playing "
            "there is nothing to interrupt, so this behaves exactly like `-play`."
            "\n\n"
            "A playlist or album is taken in full: its first track interrupts, the "
            "rest queue behind it, and the interrupted song returns after the last "
            "of them. `-remove` with the same link takes the whole thing back out."
        ),
        extras={
            "category": "Playback",
            "examples": [
                "-playnow never gonna give you up",
                "-pn -ts 1:32 never gonna give you up",
                "-pn https://youtu.be/dQw4w9WgXcQ",
            ],
            "note": (
                "`-play` adds to the back of the queue; `-playnow` cuts the line and "
                "hands the current song back afterwards. A song that was nearly over "
                "will not return. Otherwise they stack: run it again and the song "
                "you just interrupted waits its turn too, each one resuming from "
                "where it left off, most recent first."
            ),
        },
    )
    # No max_concurrency, for -play's reason: the body admits the request itself,
    # and a decorator here would refuse a spelling the flag route accepts.
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.playnow")
    async def playnow(self, ctx: commands.Context, *, url: str) -> None:
        try:
            await play_cmd.run_now(ctx, url, cog=self)
        except commands.MaxConcurrencyReached:
            # As -play: cog_command_error owns the wording for a refused request.
            raise
        except play_cmd.InterjectionFailed as e:
            await self._command_error(ctx, e.cause, title="Failed to play song now")
        except Exception as e:
            # Every failure of this spelling is a failed interjection to the user,
            # whichever stage raised it.
            await self._command_error(ctx, e, title="Failed to play song now")

    @commands.command(
        name="playnext",
        aliases=["pnx"],
        brief="queue a song at the front, without interrupting",
        usage="<url|search>",
        help=(
            "Queues your song at the front of the queue, so it plays as soon as the "
            "current song ends. Nothing is interrupted — unlike `-playnow`, whatever "
            "is playing finishes first.\n\n"
            "The same request as `-play --next`, kept as its own command. Takes the "
            "same input as `-play`, `--timestamp` included, and takes a whole "
            "playlist or album in full.\n\n"
            "Send it twice and the second one lands behind the first: each takes the "
            "front of the queue as it arrives, so they play in the order you asked."
        ),
        extras={
            "category": "Playback",
            "examples": [
                "-playnext never gonna give you up",
                "-pnx -ts 1:32 never gonna give you up",
                "-pnx https://youtu.be/dQw4w9WgXcQ",
            ],
            "note": (
                "`-play` adds to the back of the queue; `-playnext` takes the front "
                "and `-playnow` cuts in immediately. Use `-playnext` when the current "
                "song should finish."
            ),
        },
    )
    # No max_concurrency, for -play's reason: the body admits the request itself,
    # and a decorator here would refuse a spelling the flag route accepts.
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.playnext")
    async def playnext(self, ctx: commands.Context, *, url: str) -> None:
        try:
            await play_cmd.run_next(ctx, url, cog=self)
        except commands.MaxConcurrencyReached:
            # As -play: cog_command_error owns the wording for a refused request.
            raise
        except Exception as e:
            # No InterjectionFailed leg: --next interrupts nothing, so there is no
            # branch here whose failure the user asked for over the one they typed.
            await self._command_error(ctx, e, title="Failed to queue song")

    @commands.command(
        name="skip",
        aliases=["sk"],
        brief="skip to the next song in the queue",
        help=(
            "Stops the current song and immediately starts the next one in the "
            "queue. If the queue is empty the bot stays connected and idles "
            "until you queue something else.\n\n"
            "A **paused** song can be skipped too — it is dropped and the next "
            "song starts playing."
        ),
        extras={"category": "Playback", "examples": ["-skip", "-sk"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.skip")
    async def skip(self, ctx: commands.Context) -> None:
        try:
            # mps, not get_mp: -skip must not build a player.
            assert ctx.guild is not None
            await skip_cmd.run(ctx, mp=self.mps.get(ctx.guild.id))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="stop",
        aliases=["st"],
        brief="stop playback and disconnect, keeping the queue",
        help=(
            "Stops the current song, removes the Now Playing card and "
            "disconnects the bot from the voice channel. Play requests still "
            "being looked up are dropped and listed.\n\n"
            "This is the full teardown — use `-pause` if you only want to take a "
            "break, or `-clear` if you want to empty the queue but keep playing.\n\n"
            "The queue is **kept** on the server for 24 hours, so `-resume` (or "
            "the next `-play`) picks it back up where it left off. The song that "
            "was playing does not come back, but it is recorded in `-history`."
        ),
        extras={"category": "Playback", "examples": ["-stop", "-st"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.stop")
    async def stop(self, ctx: commands.Context) -> None:
        try:
            await stop_cmd.run(ctx, cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="pause",
        aliases=["po"],
        brief="pause the current song",
        help=(
            "Pauses playback and re-pins the Now Playing card, which gains a "
            "second card naming the exact position the song stopped at, who "
            "paused it and when. The queue and the bot's voice connection are "
            "kept — `-resume` picks the song back up from that position, and "
            "that second card goes away with the pause.\n\n"
            "With nothing to pause it says so, and tells an already-paused "
            "song apart from no song at all."
        ),
        extras={"category": "Playback", "examples": ["-pause", "-po"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.pause")
    async def pause(self, ctx: commands.Context) -> None:
        try:
            await pause_cmd.run(ctx, mp=self.get_mp(ctx))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="resume",
        aliases=["r"],
        brief="resume a paused song",
        help=(
            "Resumes a paused song from the position it stopped at, and re-pins "
            "the Now Playing card — with its live progress bar — to the bottom "
            "of the channel.\n\n"
            "If the bot is not in a voice channel it joins yours first and picks "
            "the previous session's queue back up, the same auto-join `-play` does."
        ),
        extras={
            "category": "Playback",
            "examples": ["-resume", "-r"],
            "note": (
                "A `-stop` or a disconnect keeps the queue for 24 hours, so "
                "`-resume` brings it back. The song that was playing comes back "
                "too — but only after a crash; an intentional `-stop` drops it."
            ),
        },
    )
    @commands.before_invoke(validate_commands)
    # Two racing -resumes both read `voice_client is None`, so validate_commands'
    # channel check fires for neither and the second MOVES the bot.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @_tracer.start_as_current_span("bot.resume")
    async def resume(self, ctx: commands.Context) -> None:
        try:
            await resume_cmd.run(ctx, cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="replay",
        aliases=["rp", "previous"],
        brief="play the last song that finished again",
        help=(
            "Plays the last song that finished again, from the beginning — the song "
            "before the one playing now, so a song skipped by mistake is one command "
            "away.\n\n"
            "A song that is playing is interrupted and comes back from where it left "
            "off once the replay ends, the way `-play --now` parks it; a **paused** "
            "one comes back playing. With nothing playing the replay plays next, and "
            "if the bot has left voice it joins your channel first."
        ),
        extras={
            "category": "Playback",
            "examples": ["-replay", "-rp", "-previous"],
            "note": (
                "`-restart` starts the song that is playing over instead. Run it "
                "again and it goes one song further back, passing over songs already "
                "waiting to resume. The replay is recorded in `-history` as a new "
                "play, requested by you."
            ),
        },
    )
    @commands.before_invoke(validate_commands)
    # One -replay per guild at a time: two read the same newest entry, and the
    # second, landing on the first's interjection, would queue the song twice. The
    # cooldown bounds how fast repeats stack parked songs; refusals hand it back.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.cooldown(1, 5.0, commands.BucketType.guild)
    @_tracer.start_as_current_span("bot.replay")
    async def replay(self, ctx: commands.Context) -> None:
        try:
            await replay_cmd.run(ctx, cog=self)
        except commands.MaxConcurrencyReached:
            # PlayRegistry.register's refusal past PLAY_INFLIGHT_MAX, as for -play.
            raise
        except Exception as e:
            await self._command_error(ctx, e, title="Failed to replay song")

    @commands.command(
        name="restart",
        aliases=["rs"],
        brief="play the current song again from the beginning",
        help=(
            "Starts the song that is playing over from 0:00.\n\n"
            "Nothing is dropped from the queue: the song plays again first, then "
            "everything behind it follows in the same order, each one a song-length "
            "further out. A **paused** song comes back playing, the way `-play` "
            "does."
        ),
        extras={
            "category": "Playback",
            "examples": ["-restart", "-rs"],
            "note": (
                "The interrupted play is recorded in `-history` at the point it "
                "reached, the way a skipped song is; the restart is recorded "
                "again when it ends. A song still at its beginning is left alone, "
                "and a song queued with a `?t=` timestamp restarts from `0:00` "
                "rather than from its timestamp. `-replay` plays the song before "
                "this one instead."
            ),
        },
    )
    @commands.before_invoke(validate_commands)
    # One -restart per guild at a time, so two callers cannot both front-insert a
    # copy. The cooldown bounds history churn — every restart writes an entry to a
    # list LTRIMmed to HISTORY_CACHE_LIMIT.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.cooldown(1, 5.0, commands.BucketType.guild)
    @_tracer.start_as_current_span("bot.restart")
    async def restart(self, ctx: commands.Context) -> None:
        try:
            await restart_cmd.run(ctx, mp=self.get_mp(ctx))
        except Exception as e:
            await self._command_error(ctx, e, title="Failed to restart song")

    @commands.command(
        name="shuffle",
        brief="randomly reorder the queue",
        help=(
            "Randomly reorders the songs waiting in the queue. Needs at least 4 "
            "queued songs to have any effect. The song currently playing is left "
            "alone — shuffling only touches what comes after it."
        ),
        extras={"category": "Queue", "examples": ["-shuffle"]},
    )
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.shuffle")
    async def shuffle(self, ctx: commands.Context) -> None:
        try:
            await shuffle_cmd.run(ctx, mp=self.get_mp(ctx))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="join",
        aliases=["summon"],
        brief="connect the bot to your voice channel",
        help=(
            "Connects the bot to the voice channel you are in and reports its "
            "latency. You rarely need this — `-play` and `-resume` join for you.\n\n"
            "If the bot is in a different voice channel it moves to yours, queue "
            "and current song included — unless someone is still listening "
            "there, in which case it stays rather than abandoning them."
        ),
        extras={"category": "Utility", "examples": ["-join", "-summon"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.join")
    async def join(self, ctx: commands.Context) -> None:
        try:
            await join_cmd.run(
                ctx,
                mp=self.get_mp(ctx),
                bot_latency=self.bot.latency,
                tracked=self._restore_tasks,
            )
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="clear",
        aliases=["c"],
        brief="empty the queue",
        help=(
            "Removes every song waiting in the queue and lists what was dropped, "
            "along with any play requests still being looked up. The song "
            "currently playing keeps going — use `-skip` to move past it "
            "or `-stop` to end the session entirely."
        ),
        extras={"category": "Queue", "examples": ["-clear", "-c"]},
    )
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.clear")
    async def clear(self, ctx: commands.Context) -> None:
        try:
            await clear_cmd.run(ctx, mp=self.get_mp(ctx), cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="remove",
        aliases=["rm"],
        brief="remove queued songs by link, by what you typed, or by position",
        usage="<link or search text> | --pos <positions>",
        help=(
            "Removes every queued song matching what you give it, reporting the "
            "positions that went and the queue that is left.\n\n"
            "**A link removes the narrowest thing it names.** The exact text or "
            "link you queued with removes that request and nothing else — so a "
            "playlist link takes back out every track it added. A song's own link "
            "removes that song however it was spelled: any copy of a YouTube link, "
            "a Spotify track link against the song it resolved to, or the link "
            "`-queue` shows. A song link copied out of a playlist takes that one "
            "track, never the playlist. A `spotify.link` or `on.soundcloud.com` "
            "short link removes what the link it stands for queued.\n\n"
            "Run it with no argument for a reminder.\n\n"
            "Play requests still being looked up match the same way and are "
            "dropped before they can be queued, so a link you just typed can be "
            "taken back during the wait.\n\n"
            "`--pos` removes by position instead: `-remove --pos 3` takes out "
            "whatever is #3 when the command runs. Several at once with spaces or "
            "commas: `-remove --pos 3, 5`."
        ),
        extras={
            "category": "Queue",
            "examples": [
                "-remove https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "-remove never gonna give you up",
                "-remove https://open.spotify.com/album/6WgSCcRfaXuBVfM2TpV0Kl",
                "-remove https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLabc",
                "-remove --pos 3",
            ],
            "note": (
                "A search term removes what that exact search queued, not anything "
                "that only looks similar. Some things it cannot match: a Spotify "
                "link to a different release of the same recording, a YouTube link "
                "against a Spotify track that has not been looked up yet, a "
                "SoundCloud track whose uploader renamed it, and a song queued "
                "before this version — for those, use the link `-queue` shows, or "
                "the collection link. The song playing or starting is never "
                "removed; `-skip` stops it. A position is the song's number in the "
                "queue when the command runs, which moves as songs end and others "
                "are added."
            ),
        },
    )
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.remove")
    async def remove(
        self, ctx: commands.Context, *, needle: Optional[str] = None
    ) -> None:
        try:
            await remove_cmd.run(ctx, needle, mp=self.get_mp(ctx), cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="now",
        aliases=["np", "rn", "nowplaying"],
        brief="show the song playing right now",
        help=(
            "Shows what is playing right now — title, who requested it, and a "
            "live progress bar.\n\n"
            "In the channel the bot is playing in, this re-pins the Now Playing "
            "card to the bottom of the channel instead of posting a copy that "
            "would immediately go stale. Anywhere else you get a static snapshot."
        ),
        extras={"category": "Queue", "examples": ["-now", "-np", "-nowplaying"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.now")
    async def now(self, ctx: commands.Context) -> None:
        try:
            await now_cmd.run(ctx, mp=self.get_mp(ctx))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="history",
        aliases=["h"],
        brief="show recently played songs",
        usage="[--limit N]",
        # Interpolated: HISTORY_MAX_LIMIT is the retention window this copy asserts.
        help=(
            "Lists the songs already played in this server, most recent first.\n\n"
            f"`--limit N` controls how many are shown ({HISTORY_MIN_LIMIT}-"
            f"{HISTORY_MAX_LIMIT}, default 10). History is stored per server and "
            f"survives a bot restart, but only the newest {HISTORY_MAX_LIMIT} plays "
            f"are kept — so `--limit {HISTORY_MAX_LIMIT}` shows the whole record."
        ),
        extras={
            "category": "Queue",
            "examples": ["-history", "-h", "-history --limit 25"],
            "note": (
                f"The newest {HISTORY_MAX_LIMIT} plays are everything this command "
                "can read. If this server's host has turned on the optional "
                "long-term archive, plays are also recorded there permanently — "
                f"but `-history` always serves the {HISTORY_MAX_LIMIT}-play window."
            ),
        },
    )
    @commands.before_invoke(validate_commands)
    # The heaviest send in the bot (up to 8 embeds plus the NP block): concurrent
    # renders would rate-limit the guild out of its own channel.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @_tracer.start_as_current_span("bot.history")
    async def history(self, ctx: commands.Context, *, flags: HistoryFlags) -> None:
        try:
            await history_cmd.run(ctx, flags, history=self.get_mp(ctx).history)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="leaderboard",
        aliases=["lb", "top"],
        brief="top listeners and songs (long-term archive)",
        usage="[--days N]",
        help=(
            "Shows this server's top 10 listeners and top 10 songs, ranked by "
            "total listening time (song and play counts included).\n\n"
            "`--days N` limits both boards to the last N days; without it they "
            "are all-time. The numbers come from this server's long-term play "
            "archive, so they cover every song since the archive was enabled — "
            "not just the recent plays `-history` shows. A song that just "
            "finished can take a moment to appear."
        ),
        extras={
            "category": "Queue",
            "examples": ["-leaderboard", "-lb", "-leaderboard --days 30"],
            "note": (
                "Available only when this server's host has enabled the "
                "optional long-term archive."
            ),
        },
    )
    # No validate_commands: needs no voice channel. Concurrency bound against the
    # pool the drainer also draws from; the 60s cache bounds the rate.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @_tracer.start_as_current_span("bot.leaderboard")
    async def leaderboard(
        self, ctx: commands.Context, *, flags: LeaderboardFlags
    ) -> None:
        try:
            await leaderboard_cmd.run(
                ctx, flags, archive=self.history_archive, redis=self.redis
            )
        except Exception as e:
            # Fixed copy: the default detail would publish the archive's host and
            # port or SchemaVersionError's runbook. The trace footer joins the span.
            await self._command_error(
                ctx,
                e,
                title="Leaderboard unavailable",
                detail="The long-term archive could not be reached. Try again in a moment.",
            )

    @commands.command(
        name="analytics",
        aliases=["an"],
        brief="charts and totals for this server (long-term archive)",
        usage="[--days N]",
        help=(
            "Shows a chart of this server's listening — plays per day by source, "
            "when the server listens, listening time, how much of each song gets "
            "played, song lengths and queue wait — with the top listeners, artists "
            "and songs beside it.\n\n"
            "`--days N` picks the window: 7, 30, 90 or 365. It covers COMPLETE "
            "days, so today is not included — `-history` shows what just played. "
            "The numbers come from this server's long-term play archive."
        ),
        extras={
            "category": "Queue",
            # cog_before_invoke skips get_mp() for it: never touches voice.
            "skips_player_setup": True,
            "examples": ["-analytics", "-an", "-analytics --days 90"],
            "note": (
                "Available only when this server's host has enabled the "
                "optional long-term archive. Times are UTC."
            ),
        },
    )
    # No validate_commands: needs no voice channel. max_concurrency bounds how
    # many run at once, the cooldown how often. See docs/ARCHITECTURE.md#analytics-rendering.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.cooldown(1, 30.0, commands.BucketType.guild)
    @_tracer.start_as_current_span("bot.analytics")
    async def analytics(self, ctx: commands.Context, *, flags: AnalyticsFlags) -> None:
        try:
            await analytics_cmd.run(
                ctx,
                flags,
                archive=self.history_archive,
                redis=self.redis,
                tasks=self._restore_tasks,
            )
        except Exception as e:
            # Fixed copy, as -leaderboard: the default detail would publish the
            # archive's host and port.
            await self._command_error(
                ctx,
                e,
                title="Analytics unavailable",
                detail=(
                    "The long-term archive could not be reached. Try again in a moment."
                ),
            )

    @commands.command(
        name="jump",
        aliases=["j"],
        brief="skip ahead to a queue position",
        usage="<position>",
        help=(
            "Skips straight to the song at that position in `-queue`: the song "
            "playing and every queued song before that one are skipped, and it "
            "plays now. `-jump 1` is the same as `-skip`.\n\n"
            "The songs it skips are removed from the queue, and the reply lists "
            "them. A paused song can be jumped from too; the new song starts "
            "playing."
        ),
        extras={
            "category": "Queue",
            "examples": ["-jump 3", "-j 3"],
            "note": (
                "A position is the song's number in the queue when the command "
                "runs, which moves as songs end and others are added. A song that "
                "is starting to play when the command runs is not skipped; `-skip` "
                "once it plays. To drop queued songs without skipping the one "
                "playing, use `-remove --pos`."
            ),
        },
    )
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.jump")
    async def jump(self, ctx: commands.Context, position: Optional[str] = None) -> None:
        try:
            # mps, not get_mp: like -skip, -jump must not build a player.
            assert ctx.guild is not None
            await jump_cmd.run(ctx, position, mp=self.mps.get(ctx.guild.id))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="queue",
        aliases=["q"],
        brief="list the songs waiting to play",
        help=(
            "Lists the songs waiting to play, in the order they will be played "
            "(up to 10, newest queue additions last). The queue is stored per "
            "server and is restored if the bot restarts."
        ),
        extras={"category": "Queue", "examples": ["-queue", "-q"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.queue")
    async def queue(self, ctx: commands.Context) -> None:
        try:
            await queue_cmd.run(ctx, mp=self.get_mp(ctx))
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="volume",
        aliases=["v", "vol", "sound"],
        brief="set playback volume (0-100)",
        usage="<0-100>",
        help=(
            "Sets playback volume as a percentage between 0 and 100.\n\n"
            "It does not change the song playing now. The bot also builds the "
            "song after it ahead of time, at whatever the level was then, so a "
            "change usually lands **two songs** from here — sooner only if "
            "nothing has been built yet. It is saved per server, so it still "
            "applies after a restart. `-settings volume` shows and changes the "
            "same saved level."
        ),
        extras={"category": "Playback", "examples": ["-volume 50", "-vol 100"]},
    )
    @commands.before_invoke(validate_commands)
    @_tracer.start_as_current_span("bot.volume")
    async def volume(self, ctx: commands.Context, volume: str) -> None:
        try:
            await volume_cmd.run(
                ctx, volume, mp=self.get_mp(ctx), guild_settings=self.guild_settings
            )
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="ping",
        aliases=["latency", "l", "delay", "health", "status"],
        brief="bot & dependency health + versions",
        help=(
            "Live health check: round-trip latency to Discord, Redis, Spotify, "
            "Postgres and the OTEL collector, plus the running bot / yt-dlp / "
            "ffmpeg versions. The message posts instantly and fills in as each "
            "dependency answers; the embed colour tracks the worst one. The "
            "Spotify row also reports the optional source's state: not "
            "configured, or configured with credentials Spotify rejected."
        ),
        extras={"category": "Utility", "examples": ["-ping", "-health"]},
    )
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @_tracer.start_as_current_span("bot.ping")
    async def ping(self, ctx: commands.Context) -> None:
        try:
            await ping_cmd.run(ctx, cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    # ── Debug mode ────────────────────────────────────────────────────────────
    # The state machine is DebugSettings (src/debug.py).

    def debug_suffix(
        self, ctx: commands.Context, *, host_metrics: bool = True
    ) -> Optional[str]:
        """The dashboards' debug footer, for a ctx rather than a guild."""
        return self.debug_settings.footer(ctx.guild, host_metrics=host_metrics)

    async def _hydrate_configs(self, ids: Optional[Sequence[int]] = None) -> None:
        """One bounded GuildSettings.hydrate pass over `ids` (default: every guild),
        then a background retry for any guild it could not read, so a caller
        awaiting this returns after one pass even while Redis stays down. A full
        pass replaces every retry running when it began, whose guilds it covers; a
        pass over a joined guild leaves them running. bot.guilds is empty until
        READY, so cog_load's pass covers an extension reload and on_ready's a cold
        start."""
        superseded = list(self._hydrate_retries) if ids is None else []
        omitted = await self.guild_settings.hydrate(
            [guild.id for guild in self.bot.guilds] if ids is None else ids
        )
        for retry in superseded:
            retry.cancel()
        if not omitted:
            return
        retry = spawn_background(
            self.guild_settings.retry_hydrate(omitted), self._restore_tasks
        )
        self._hydrate_retries.add(retry)
        retry.add_done_callback(self._hydrate_retries.discard)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Read a joined guild's stored settings into the cache, as the startup pass
        does for the guilds present at READY."""
        await self._hydrate_configs([guild.id])

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Registration only — see GuildSettings.forget."""
        await self.guild_settings.forget(guild.id)

    @commands.command(
        name="debug",
        aliases=["dbg"],
        brief="diagnostic snapshot; toggle debug mode",
        usage="[--enable | --disable]",
        help=(
            "Shows what this bot is running: versions, and this server's voice "
            "state and changed settings. The bot's operator also sees host details — "
            "build, configuration, uptime, storage and health checks.\n\n"
            "`--enable` turns debug mode on for this server, which adds a footer to "
            "every embed the bot sends here — including the live Now Playing card, "
            "which refreshes its numbers alongside the progress bar. A reply's "
            "footer carries the trace id: paste it to the operator and they can find "
            "the exact request in the logs. (The Now Playing card shows the runtime "
            "numbers but no trace id: it re-renders under a new request every few "
            "seconds.) `--disable` turns it back off. The choice is saved and "
            "survives restarts; a server that never set it follows "
            "the host's default, or the operator's `-settings bot debug-default` "
            "until restart. "
            "Toggling needs the **Manage Server** permission.\n\n"
            'Where `-ping` answers "are my dependencies up, and how fast?", this '
            'answers "what is running, and is it configured the way it should be?".'
        ),
        extras={
            "category": "Utility",
            # cog_before_invoke skips get_mp() for it: it reports on the player.
            "skips_player_setup": True,
            "examples": ["-debug", "-debug --enable", "-debug --disable"],
            "note": (
                "Debug mode is per server and only changes what is DISPLAYED — "
                "never how the bot plays, queues or stores anything. Credentials "
                "are never shown, only whether they are set."
            ),
        },
    )
    # No validate_commands: needs no voice channel. The snapshot does real IO.
    @commands.max_concurrency(1, commands.BucketType.guild, wait=False)
    @_tracer.start_as_current_span("bot.debug")
    async def debug(self, ctx: commands.Context, *, arg: str = "") -> None:
        try:
            await debug_cmd.run(ctx, arg, cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    @commands.command(
        name="settings",
        aliases=["config", "cfg", "prefs"],
        brief="view or change this server's settings",
        usage="[bot] [<setting> [<value> | reset]]",
        help=(
            "Shows this server's settings: each one's value, what it does, and the "
            "command that changes it. `-settings bot` does the same for the bot-wide "
            "settings, for the bot's operator."
        ),
        extras={
            "category": "Utility",
            # cog_before_invoke neither builds nor re-homes a player for it.
            "skips_player_setup": True,
            "examples": [
                "-settings",
                "-settings leave-when-idle 10:00",
                "-settings volume reset",
            ],
            "note": (
                "Changing a setting needs Manage Server. Volume can also be changed "
                "from the bot's voice channel, or from any voice channel while the "
                "bot isn't in one. The bot's operator can change any of them."
            ),
        },
    )
    # No max_concurrency: server writes serialize on GuildSettings' per-guild lock,
    # bot writes on BotSettings' lock, and every Redis call is bounded, so a
    # wait=True bucket would only queue views.
    @_tracer.start_as_current_span("bot.settings")
    async def settings(self, ctx: commands.Context, *, arg: str = "") -> None:
        try:
            await settings_cmd.run(ctx, arg, cog=self)
        except Exception as e:
            await self._command_error(ctx, e)

    # ── Restart recovery listeners ────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Cold start or session loss (not a WebSocket resume): hydrate, then one
        recovery task per guild."""
        if self.redis is None:
            return
        # Claimed synchronously, so two READYs in quick succession cannot both
        # sweep. A later READY could find no new orphan: a reconnect never shrinks
        # discord.py's guild cache.
        sweep = not self._orphan_sweep_claimed
        self._orphan_sweep_claimed = True
        spawn_background(self._recover_after_ready(sweep=sweep), self._restore_tasks)

    async def _recover_after_ready(self, *, sweep: bool = False) -> None:
        """The hydrate pass before the restores: its batches hold one pool
        connection at a time, and the per-guild fan-out after it is what reaches
        the pool's cap, which raises rather than queueing. Then, when `sweep`, the
        orphan config sweep, once every restore has returned. It runs only in a
        process that owns every shard (shard_ids None): a subset sees a subset of
        guilds, and every other guild would look departed."""
        await self._hydrate_configs()
        restores = [
            spawn_background(restore_guild(self, guild), self._restore_tasks)
            for guild in self.bot.guilds
        ]
        application_id = self.bot.application_id
        # getattr: shard_ids is AutoShardedBot's; a plain Bot runs every shard.
        shard_ids = getattr(self.bot, "shard_ids", None)
        if not sweep or shard_ids is not None or application_id is None:
            return
        if restores:
            # asyncio.wait, not gather: cancelling this task must not cancel them.
            await asyncio.wait(restores)
        await self.guild_settings.sweep_orphans(
            is_member=lambda guild_id: self.bot.get_guild(guild_id) is not None,
            application_id=application_id,
        )

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Registration only — see VoiceWatchdog (src/recovery.py)."""
        await self.voice_watchdog.on_voice_state_update(member, before, after)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicBot(bot))
