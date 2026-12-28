"""Tests for src/musicbot.py — voice permission validation, queue source dispatch, and latency color."""

import asyncio
import inspect
import time
from typing import Any, Optional, cast
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from discord.ext import commands
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

import src.debug as debug_mode
import src.recovery as recovery
from src.config import SpotifyStatus
from src.guild_state import HistoryEntry
from src.recovery import _Countdown
from src.musicbot import MusicBot, SpotifyDisabledError
from src.play_placement import check_voice_permissions, play_takes_the_queue
from src.sources import UnsupportedSpotifyLinkError
from src.spotify import SpotifyAuthError
from tests.helpers import (
    Ask,
    admit,
    described,
    make_mock_task,
)

# Ask-time analytics for direct queue_source/_enqueue_playlist calls — the real
# command paths mint this at dispatch from ctx.message.created_at + enqueue_depth.
_ANALYTICS: Ask = {"queued_at": 1752530000.5, "queue_position": 0}
_ORIGIN = "https://yt.com/v=origin"


class TestCommandErrorRendering:
    """_command_error must not leak yt-dlp's raw error text to the user."""

    async def test_extraction_error_renders_its_user_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        from src.youtube import ExtractionError

        err = ExtractionError(
            "ERROR: [youtube] v9: Video unavailable",
            original_type="DownloadError",
            expected=True,
        )
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        detail = call.args[2]
        assert detail == "[youtube] v9: Video unavailable"
        assert "ExtractionError" not in detail  # not the raw type: message form

    async def test_unexpected_extraction_error_is_generic(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        from src.youtube import ExtractionError

        err = ExtractionError(
            "ERROR: boom; please report this issue on https://github.com/yt-dlp/yt-dlp",
            expected=False,
        )
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        detail = call.args[2]
        assert "github.com" not in detail
        assert "unexpected error" in detail

    async def test_a_slow_spotify_playlist_renders_its_user_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Its own type exists so the channel gets a sentence rather than
        `**SpotifyPlaylistTooSlowError:** spotify playlist walk exceeded 120.0s`.
        Dropping it from the user-safe tuple is silent: the command still fails,
        just unreadably."""
        from src.spotify import SpotifyPlaylistTooSlowError

        err = SpotifyPlaylistTooSlowError(100, 4200, whole_walk=True)
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        detail = call.args[2]
        assert detail == err.user_message
        assert "SpotifyPlaylistTooSlowError" not in detail

    async def test_an_unsupported_spotify_link_renders_its_user_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        from src.sources import UnsupportedSpotifyLinkError

        err = UnsupportedSpotifyLinkError("album")
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        assert call.args[2] == err.user_message
        assert "UnsupportedSpotifyLinkError" not in call.args[2]

    async def test_an_unresolved_short_link_renders_its_user_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        from src.short_links import UnresolvedShortLinkError

        err = UnresolvedShortLinkError()
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        assert call.args[2] == err.user_message

    async def test_a_stalled_spotify_page_renders_the_other_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        from src.spotify import SpotifyPlaylistTooSlowError

        err = SpotifyPlaylistTooSlowError(1, 0, whole_walk=False)
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        assert call.args[2] == err.user_message

    @pytest.mark.parametrize(
        "err",
        [
            UnsupportedSpotifyLinkError("Spotify 'artist' links aren't supported."),
            SpotifyAuthError(401, "endpoint: https://api.spotify.com/v1/albums/x"),
            SpotifyDisabledError(SpotifyStatus.DISABLED),
        ],
        ids=["unsupported-link", "rejected-credentials", "spotify-disabled"],
    )
    async def test_a_spotify_link_failure_renders_its_user_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock, err: Any
    ) -> None:
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, err)

        assert (call := send_embed.await_args) is not None
        detail = call.args[2]
        assert detail == err.user_message
        assert type(err).__name__ not in detail
        assert "api.spotify.com" not in detail

    async def test_a_plain_exception_still_renders_type_and_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        with (
            patch("src.musicbot.send_embed", new=AsyncMock()) as send_embed,
            patch("src.musicbot.record_span_error"),
        ):
            await music_bot._command_error(mock_ctx, ValueError("nope"))

        assert (call := send_embed.await_args) is not None
        assert call.args[2] == "**ValueError:** nope"


class TestCheckVoicePermissions:
    def test_rejects_non_member_user(self) -> None:
        user = MagicMock(spec=discord.User)
        assert check_voice_permissions(user, None, "play") is not None

    def test_rejects_member_not_in_voice_channel(self) -> None:
        member = MagicMock(spec=discord.Member)
        member.voice = None
        assert check_voice_permissions(member, None, "play") is not None

    def test_rejects_wrong_voice_channel_for_non_play(self) -> None:
        member = MagicMock(spec=discord.Member)
        channel_a = MagicMock()
        channel_b = MagicMock()
        member.voice = MagicMock()
        member.voice.channel = channel_a
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = channel_b
        assert check_voice_permissions(member, vc, "skip") is not None

    @staticmethod
    def _elsewhere(*members_are_bots: bool) -> tuple[MagicMock, MagicMock]:
        """A member in one channel and a voice client in another, whose members
        are bots or humans as given."""
        member = MagicMock(spec=discord.Member)
        member.voice = MagicMock()
        member.voice.channel = MagicMock(spec=discord.VoiceChannel)
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = MagicMock(spec=discord.VoiceChannel)
        vc.channel.members = [
            MagicMock(spec=discord.Member, bot=is_bot) for is_bot in members_are_bots
        ]
        return member, vc

    def test_join_takes_the_bot_from_a_channel_with_no_listener(self) -> None:
        member, vc = self._elsewhere(True)  # only the bot itself
        assert check_voice_permissions(member, vc, "join") is None

    def test_join_ignores_other_bots_when_counting_listeners(self) -> None:
        member, vc = self._elsewhere(True, True)
        assert check_voice_permissions(member, vc, "join") is None

    def test_join_leaves_the_bot_with_a_listener(self) -> None:
        member, vc = self._elsewhere(True, False)
        assert "already being used" in str(check_voice_permissions(member, vc, "join"))

    def test_only_join_is_exempt_in_an_empty_channel(self) -> None:
        """Nothing but -join moves the bot, so -skip from elsewhere would act on a
        channel its author is not in, listener or not."""
        member, vc = self._elsewhere(True)
        assert check_voice_permissions(member, vc, "skip") is not None

    def test_allows_play_in_different_channel(self) -> None:
        member = MagicMock(spec=discord.Member)
        member.voice = MagicMock()
        member.voice.channel = MagicMock()
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = MagicMock()  # different from member's channel — OK for play
        assert check_voice_permissions(member, vc, "play") is None

    def test_passes_valid_member_in_correct_channel(self) -> None:
        member = MagicMock(spec=discord.Member)
        channel = MagicMock()
        member.voice = MagicMock()
        member.voice.channel = channel
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = channel
        assert check_voice_permissions(member, vc, "skip") is None

    def test_passes_when_no_voice_client(self) -> None:
        member = MagicMock(spec=discord.Member)
        member.voice = MagicMock()
        member.voice.channel = MagicMock()
        assert check_voice_permissions(member, None, "skip") is None

    def test_rejects_an_interjecting_play_in_a_different_channel(self) -> None:
        """-play's exemption is for QUEUEING into a session running elsewhere,
        which costs its listeners nothing. An interjection STOPS what that channel
        is hearing, so it is gated like every other command — otherwise a member
        in channel B can cut the song for a room they are not in."""
        member = MagicMock(spec=discord.Member)
        member.voice = MagicMock()
        member.voice.channel = MagicMock()
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = MagicMock()  # not the member's channel
        assert (
            check_voice_permissions(member, vc, "play", queue_control=True) is not None
        )

    def test_an_interjecting_play_in_the_same_channel_is_fine(self) -> None:
        member = MagicMock(spec=discord.Member)
        channel = MagicMock()
        member.voice = MagicMock()
        member.voice.channel = channel
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = channel
        assert check_voice_permissions(member, vc, "play", queue_control=True) is None


class TestPlayTakesTheQueue:
    """What the voice gate reads to decide whether a -play is queue control. It is
    a before_invoke hook, and Command.prepare() parses before call_before_hooks, so
    the parsed argument is in ctx.kwargs by then."""

    @staticmethod
    def _ctx(url: str) -> MagicMock:
        ctx = MagicMock()
        ctx.kwargs = {"url": url}
        return ctx

    @staticmethod
    def _vc(*, paused: bool, channel: Optional[MagicMock] = None) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_paused.return_value = paused
        # Explicit: check_voice_permissions compares this against the author's,
        # and an unset one on a spec'd mock raises rather than answering.
        vc.channel = (
            channel if channel is not None else MagicMock(spec=discord.VoiceChannel)
        )
        return vc

    def test_no_voice_client_never_interjects(self) -> None:
        assert play_takes_the_queue(self._ctx("--now song"), None) is False

    def test_the_flag_says_so(self) -> None:
        assert (
            play_takes_the_queue(self._ctx("--now song"), self._vc(paused=False))
            is True
        )

    def test_a_plain_play_appends(self) -> None:
        assert play_takes_the_queue(self._ctx("song"), self._vc(paused=False)) is False

    def test_the_next_flag_says_so_too(self) -> None:
        """`--next` interrupts nothing but decides what the channel hears next, which
        is queue control — what -skip, -shuffle, -remove and -clear are gated on.
        -play's exemption exists because APPENDING costs other listeners nothing."""
        assert (
            play_takes_the_queue(self._ctx("--next song"), self._vc(paused=False))
            is True
        )

    def test_a_paused_song_interjects_without_the_flag(self) -> None:
        """-play on a paused song interrupts it to bring it back playing, so it
        has always been an interjection — and has always carried -play's
        exemption. Closing that is why this reads the pause state too."""
        assert play_takes_the_queue(self._ctx("song"), self._vc(paused=True)) is True

    def test_a_trailing_flag_is_not_the_flag(self) -> None:
        """Same leading-token rule as everywhere else: the gate must agree with
        the body about what counts, or one refuses what the other would append."""
        assert (
            play_takes_the_queue(self._ctx("song --now"), self._vc(paused=False))
            is False
        )

    def test_a_command_with_no_url_argument_falls_out(self) -> None:
        ctx = MagicMock()
        ctx.kwargs = {}
        assert play_takes_the_queue(ctx, self._vc(paused=False)) is False


class TestValidateCommandsGatesQueueControl:
    """The hook wires the two halves together. Both are tested apart above, and
    both stay green if the hook stops passing the flag — so this is what proves a
    cross-channel `-p --now` / `-p --next` is actually refused end to end."""

    @staticmethod
    def _ctx(url: str, *, same_channel: bool) -> MagicMock:
        ctx = MagicMock()
        ctx.kwargs = {"url": url}
        ctx.command.name = "play"
        channel = MagicMock()
        ctx.author = MagicMock(spec=discord.Member)
        ctx.author.voice = MagicMock()
        ctx.author.voice.channel = channel
        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = channel if same_channel else MagicMock()
        vc.is_paused.return_value = False
        ctx.voice_client = vc
        ctx.send = AsyncMock()
        return ctx

    @pytest.mark.parametrize("flag", ["--now", "--next"])
    async def test_a_cross_channel_queue_control_is_refused(
        self, music_bot: MusicBot, flag: str
    ) -> None:
        ctx = self._ctx(f"{flag} song", same_channel=False)
        with pytest.raises(commands.CommandError):
            await music_bot.validate_commands(ctx)
        assert "already being used" in described(ctx.send.call_args.kwargs["embed"])

    async def test_a_cross_channel_plain_play_is_still_allowed(
        self, music_bot: MusicBot
    ) -> None:
        """The exemption survives for queueing, which is what it was for."""
        ctx = self._ctx("song", same_channel=False)
        await music_bot.validate_commands(ctx)
        ctx.send.assert_not_awaited()

    @pytest.mark.parametrize("flag", ["--now", "--next"])
    async def test_a_same_channel_queue_control_is_allowed(
        self, music_bot: MusicBot, flag: str
    ) -> None:
        ctx = self._ctx(f"{flag} song", same_channel=True)
        await music_bot.validate_commands(ctx)
        ctx.send.assert_not_awaited()


# ── __init__, get_mp, cleanup, validate_commands, on_ready ──


class TestMusicBotInit:
    @pytest.fixture(autouse=True)
    def _spotify_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "x")
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "y")

    def test_sets_bot_attribute(self, mock_bot: MagicMock) -> None:
        assert MusicBot(mock_bot).bot is mock_bot

    def test_mps_starts_empty(self, mock_bot: MagicMock) -> None:
        assert MusicBot(mock_bot).mps == {}

    def test_voice_watchdog_starts_with_no_countdowns(
        self, mock_bot: MagicMock
    ) -> None:
        assert MusicBot(mock_bot).voice_watchdog._countdowns == {}

    def test_reads_redis_from_bot(self, mock_bot: MagicMock) -> None:
        mock_redis = MagicMock()
        mock_bot.redis = mock_redis
        assert MusicBot(mock_bot).redis is mock_redis

    def test_reads_history_archive_from_bot(self, mock_bot: MagicMock) -> None:
        # -ping's Postgres row reads this. MusicBotApp.setup_hook builds the
        # archive before load_extension constructs the cog, so it is always set
        # on a real bot.
        archive = MagicMock()
        mock_bot.history_archive = archive
        assert MusicBot(mock_bot).history_archive is archive

    def test_missing_history_archive_is_none_not_an_error(
        self, mock_bot: MagicMock
    ) -> None:
        # A bot without the attribute (tests, or a cog built outside MusicBotApp)
        # must still construct — the Postgres row degrades to n/a instead.
        del mock_bot.history_archive
        assert MusicBot(mock_bot).history_archive is None


class TestGetMp:
    def test_returns_existing_player_and_sets_context(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.set_context = MagicMock()
        music_bot.mps[mock_guild.id] = mp
        result = music_bot.get_mp(mock_ctx)
        assert result is mp
        mp.set_context.assert_called_once_with(mock_ctx)

    def test_creates_new_player_for_unknown_guild(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        mock_mp = MagicMock()
        mock_mp.start = MagicMock()
        with patch("src.musicbot.MusicPlayer.from_context", return_value=mock_mp):
            result = music_bot.get_mp(mock_ctx)
        assert result is mock_mp
        mock_mp.start.assert_called_once()
        assert mock_guild.id in music_bot.mps


class TestCleanup:
    @staticmethod
    def _make_minimal_mp(
        music_bot: MusicBot, mock_guild: MagicMock, **overrides: Any
    ) -> MagicMock:
        mp = MagicMock()
        mp._prefetch_task = None
        mp._restore_task = None
        mp._player = None
        mp.store = None
        mp._progress_task = None
        mp._pause_debounce_task = None
        mp._heartbeat_task = None
        mp.retire_np_host_on_stop = AsyncMock()
        mp.update_activity = AsyncMock()
        # None = nothing was playing, the shape most of these tests mean. A bare
        # MagicMock attribute would read truthy and put a non-awaitable into
        # cleanup's gather; tests about the teardown itself override it.
        mp.claim_current_song_for_history = MagicMock(return_value=None)
        mp.history.add = AsyncMock()
        for attr, val in overrides.items():
            setattr(mp, attr, val)
        music_bot.mps[mock_guild.id] = mp
        return mp

    async def test_does_not_cancel_current_task(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """cleanup() skips cancellation when the alone-timer is the running task (self-cancel guard)."""
        current = asyncio.current_task()
        assert current is not None, "test must run inside an asyncio.Task"
        # Simulate the countdown calling cleanup on itself.
        music_bot.voice_watchdog._countdowns[mock_guild.id] = _Countdown(
            task=current, rejoined=asyncio.Event()
        )

        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        # If the guard were missing, current_task().cancel() would have been called
        # and this coroutine would receive CancelledError at the next await.
        assert not current.cancelled()
        assert mock_guild.id not in music_bot.voice_watchdog._countdowns

    async def test_disconnects_voice_client_forcing_the_clear(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """Discord has the bot in a channel, so the clear is forced. Unforced, a
        handshake abandoned before it reached `connected` leaves the bot there and
        the next join is deduplicated away into a 10s timeout —
        TestVoiceDisconnectContract pins that the flag is what decides it."""
        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client.disconnect = AsyncMock()
        mock_guild.me.voice = MagicMock(spec=discord.VoiceState)
        mock_guild.me.voice.channel = MagicMock(spec=discord.VoiceChannel)

        await music_bot.cleanup(mock_guild)

        mock_guild.voice_client.disconnect.assert_awaited_once_with(force=True)

    @pytest.mark.parametrize(
        "shape",
        [
            lambda g: setattr(g, "me", None),
            lambda g: setattr(g.me, "voice", None),
            lambda g: setattr(
                g.me, "voice", MagicMock(spec=discord.VoiceState, channel=None)
            ),
        ],
        ids=["no-bot-member", "no-voice-state", "state-without-channel"],
    )
    async def test_the_disconnect_is_unforced_with_nothing_to_clear(
        self, music_bot: MusicBot, mock_guild: MagicMock, shape: Any
    ) -> None:
        """Forcing costs a wait on a VOICE_STATE_UPDATE that only arrives when there
        was a voice state to clear. cleanup() has already popped the player, so a
        wait taken for nothing leaves the guild holding a dead voice client and no
        player — where a -play reads the warm path and never joins."""
        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client.disconnect = AsyncMock()
        shape(mock_guild)

        await music_bot.cleanup(mock_guild)

        mock_guild.voice_client.disconnect.assert_awaited_once_with(force=False)

    async def test_an_unconfirmed_disconnect_cannot_hold_the_teardown(
        self,
        music_bot: MusicBot,
        mock_guild: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stale voice state forces a clear Discord never confirms. The guild has
        no player for as long as the disconnect waits, so the wait is capped."""
        store = MagicMock()
        store.clear_connection = AsyncMock()
        store.refresh_ttl = AsyncMock()
        self._make_minimal_mp(music_bot, mock_guild, store=store)

        async def _never_confirmed(**_: Any) -> None:
            await asyncio.Event().wait()

        mock_guild.voice_client.disconnect = AsyncMock(side_effect=_never_confirmed)
        monkeypatch.setattr(recovery, "VOICE_CLEAR_WAIT_SECS", 0.05)

        async with asyncio.timeout(5):
            await music_bot.cleanup(mock_guild)

        store.clear_connection.assert_awaited_once()

    async def test_cancels_the_in_flight_cold_join(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """The cold join is the one task that can put the bot BACK in the channel
        after the disconnect below takes it out. TestPlayRegistry pins what the
        cancel itself does."""
        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client.disconnect = AsyncMock()
        music_bot._plays.cancel_join = AsyncMock()

        await music_bot.cleanup(mock_guild)

        music_bot._plays.cancel_join.assert_awaited_once_with(mock_guild.id)

    async def test_a_live_cold_join_is_cancelled_before_the_disconnect(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        """Through the real registry: a join registered the way -play registers it.
        Cancelled after the disconnect, it could still send op 4 and put the bot
        back in the channel the teardown just cleared."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        req = admit(music_bot, mock_ctx, mp)
        started = asyncio.Event()

        async def _join() -> None:
            started.set()
            try:
                await asyncio.Event().wait()  # a handshake that never lands
            except asyncio.CancelledError:
                order.append("join cancelled")
                raise

        tracked: set[asyncio.Task[Any]] = set()
        join, _owns = music_bot._plays.cold_join(req, joiner=_join, tracked=tracked)
        await started.wait()
        mock_guild.voice_client.disconnect = AsyncMock(
            side_effect=lambda **_: order.append("disconnect")
        )
        mock_guild.me.voice = None

        await music_bot.cleanup(mock_guild)

        assert join.cancelled()
        assert order == ["join cancelled", "disconnect"]

    async def test_a_join_that_raises_on_cancel_still_lets_the_teardown_finish(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        """The join task runs a whole command, so its way out can raise something
        other than CancelledError. The disconnect and clear_connection() after it
        are what stop the bot and keep on_ready from recovering the guild."""
        store = MagicMock()
        store.clear_connection = AsyncMock()
        store.refresh_ttl = AsyncMock()
        mp = self._make_minimal_mp(music_bot, mock_guild, store=store)
        req = admit(music_bot, mock_ctx, mp)
        started = asyncio.Event()

        async def _join() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("join's own teardown failed") from None

        tracked: set[asyncio.Task[Any]] = set()
        music_bot._plays.cold_join(req, joiner=_join, tracked=tracked)
        await started.wait()
        mock_guild.voice_client.disconnect = AsyncMock()

        await music_bot.cleanup(mock_guild)

        mock_guild.voice_client.disconnect.assert_awaited_once()
        store.clear_connection.assert_awaited_once()

    async def test_a_task_that_raises_on_cancel_does_not_stop_the_others(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        cancelled: list[str] = []

        async def _raises_on_cancel() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise RuntimeError("prefetch teardown failed") from None

        async def _parks() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append("player")
                raise

        prefetch = asyncio.ensure_future(_raises_on_cancel())
        player = asyncio.ensure_future(_parks())
        await asyncio.sleep(0)
        store = MagicMock()
        store.clear_connection = AsyncMock()
        store.refresh_ttl = AsyncMock()
        self._make_minimal_mp(
            music_bot, mock_guild, _prefetch_task=prefetch, _player=player, store=store
        )
        mock_guild.voice_client.disconnect = AsyncMock()

        await music_bot.cleanup(mock_guild)

        assert cancelled == ["player"] and player.cancelled()
        mock_guild.voice_client.disconnect.assert_awaited_once()
        store.clear_connection.assert_awaited_once()

    async def test_cancels_the_join_on_its_own_task_not_a_gather_child(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """cancel_join never cancels the task that calls it, which it decides by
        current_task(). Inside asyncio.gather that is the gather's child, so a
        cleanup running on the join's own task would cancel itself mid-teardown."""
        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client.disconnect = AsyncMock()
        seen: list[Optional[asyncio.Task[Any]]] = []

        async def _record(_guild_id: int) -> None:
            seen.append(asyncio.current_task())

        music_bot._plays.cancel_join = _record  # pyright: ignore[reportAttributeAccessIssue]
        cleanup = asyncio.ensure_future(music_bot.cleanup(mock_guild))
        await cleanup

        assert seen == [cleanup]

    async def test_removes_guild_from_mps(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        assert mock_guild.id not in music_bot.mps

    async def test_cancels_in_flight_prefetch_task(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        task = AsyncMock(spec=asyncio.Task)
        task.done.return_value = False
        task.cancel = MagicMock()
        self._make_minimal_mp(music_bot, mock_guild, _prefetch_task=task)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        task.cancel.assert_called_once()

    async def test_cancels_in_flight_progress_task(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        task = AsyncMock(spec=asyncio.Task)
        task.done.return_value = False
        task.cancel = MagicMock()
        self._make_minimal_mp(music_bot, mock_guild, _progress_task=task)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        task.cancel.assert_called_once()

    async def test_cancels_in_flight_pause_debounce_task(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        task = AsyncMock(spec=asyncio.Task)
        task.done.return_value = False
        task.cancel = MagicMock()
        self._make_minimal_mp(music_bot, mock_guild, _pause_debounce_task=task)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        task.cancel.assert_called_once()

    async def test_cancels_in_flight_heartbeat_task(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """Left running it keeps writing last_position_secs — and refreshing the
        state key's TTL — over fields clear_connection() is about to delete."""
        task = AsyncMock(spec=asyncio.Task)
        task.done.return_value = False
        task.cancel = MagicMock()
        self._make_minimal_mp(music_bot, mock_guild, _heartbeat_task=task)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        task.cancel.assert_called_once()

    async def test_retires_np_host_after_task_cancellation(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """-stop / alone-disconnect must dispose of the NP host (delete a
        dedicated NP message, strip a response host) so no message keeps a
        mid-song bar frozen by the stop — and only after the progress/loop
        tasks are down, so no tick can race the retire."""
        call_order: list[str] = []

        class _AwaitableTask:
            def done(self) -> bool:
                return False

            def cancel(self, msg: Any = None) -> None:
                call_order.append("cancel")

            def __await__(self) -> Iterator[Any]:
                return iter([])  # completes immediately, no exception

        mp = self._make_minimal_mp(
            music_bot, mock_guild, _progress_task=_AwaitableTask()
        )
        mp.retire_np_host_on_stop = AsyncMock(
            side_effect=lambda: call_order.append("retire")
        )
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        assert call_order == ["cancel", "retire"]

    async def test_resets_activity_after_disconnecting(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """A stopped bot must not keep advertising the song it stopped. The reset
        runs after the disconnect: until the voice client is gone it still registers
        as playing, so update_activity() bails and the stale presence survives."""
        call_order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.update_activity = AsyncMock(
            side_effect=lambda song: call_order.append("activity")
        )
        mock_guild.voice_client.disconnect = AsyncMock(
            side_effect=lambda force: call_order.append("disconnect")
        )

        await music_bot.cleanup(mock_guild)

        assert call_order == ["disconnect", "activity"]
        mp.update_activity.assert_awaited_once_with(None)

    async def test_cancels_running_alone_timer(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        timer = make_mock_task()
        music_bot.voice_watchdog._countdowns[mock_guild.id] = _Countdown(
            task=timer, rejoined=asyncio.Event()
        )

        self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        timer.cancel.assert_called_once()
        assert mock_guild.id not in music_bot.voice_watchdog._countdowns

    async def test_noop_cleanup_does_not_error_without_timer(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        # No timer on the watchdog — cleanup must not raise KeyError.
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)  # guild not in mps either — pure noop

    async def test_clears_store_connection_on_cleanup(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        store = MagicMock()
        store.clear_connection = AsyncMock()
        store.refresh_ttl = AsyncMock()
        mp = self._make_minimal_mp(music_bot, mock_guild, store=store)
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)
        mp.store.clear_connection.assert_awaited_once()
        mp.store.refresh_ttl.assert_awaited_once()

    async def test_records_the_song_abandoned_mid_play(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """Every teardown converges here — -stop, the alone-disconnect, and an
        external voice kick — so one write site covers all three. Without it the
        song a listener was hearing when the bot left is lost outright: it is not
        in the queue, and the loop is cancelled before its own write site runs."""
        entry = HistoryEntry(guild_id=mock_guild.id, title="Abandoned")
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.claim_current_song_for_history = MagicMock(return_value=entry)
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        mp.history.add.assert_awaited_once_with(entry)

    async def test_records_before_the_np_host_is_retired(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """The claim reads the live NP host, and retire_np_host_on_stop() disposes
        of it — so the claim has to happen first or the entry loses the ids."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.claim_current_song_for_history = MagicMock(
            side_effect=lambda: (
                order.append("claim") or HistoryEntry(guild_id=mock_guild.id, title="x")
            )
        )
        mp.retire_np_host_on_stop = AsyncMock(
            side_effect=lambda: order.append("retire")
        )
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        assert order == ["claim", "retire"]

    async def test_every_command_opens_a_span(self, music_bot: MusicBot) -> None:
        """Repo convention: every command body runs inside its own
        bot.<name> span, or its errors and timings never reach Tempo. -remove
        shipped without one and nothing noticed, so this asserts the decorator SET
        rather than any single member of it."""

        missing = []
        for cmd in music_bot.get_commands():
            src = inspect.getsource(cmd.callback)
            header = src.split("async def ", 1)[0]
            if f'start_as_current_span("bot.{cmd.name}")' not in header:
                missing.append(cmd.name)

        assert missing == [], f"commands with no span: {missing}"

    async def test_cleanup_retires_the_player_before_its_first_await(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """Verdict ① of place() reads MusicPlayer.retired, and cleanup() is its only
        producer. Without this call — or with it past the teardown gather — a -play
        that resolved across a -stop places into a torn-down player and the entry
        lands in the Redis mirror alone, for the next restore to resurrect."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.mark_retired = MagicMock(side_effect=lambda: order.append("retire"))

        async def _cancel(task: Any) -> None:
            order.append("await")

        mock_guild.voice_client = None
        with patch("src.musicbot.cancel_task", new=_cancel):
            await music_bot.cleanup(mock_guild)

        mp.mark_retired.assert_called_once()
        assert order and order[0] == "retire", order

    async def test_the_claim_precedes_every_await_in_cleanup(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """The claim is synchronous SO THAT no await can open a window for the
        loop to record the same song. Ordering against the retire is not enough to
        pin that: moving the claim after the teardown gather leaves the retire
        later still. This asserts the claim runs before the first suspension."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.claim_current_song_for_history = MagicMock(
            side_effect=lambda: (
                order.append("claim") or HistoryEntry(guild_id=mock_guild.id, title="x")
            )
        )

        async def _cancel(task: Any) -> None:
            order.append("await")

        mp.retire_np_host_on_stop = AsyncMock(
            side_effect=lambda: order.append("retire")
        )
        mock_guild.voice_client = None

        with patch("src.musicbot.cancel_task", new=_cancel):
            await music_bot.cleanup(mock_guild)

        assert order[0] == "claim", order

    async def test_the_history_write_never_delays_the_disconnect(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """The write is Redis + outbox IO and nothing below reads it. Inside the
        teardown gather it delayed the silence -stop asked for, because gather
        completes on its SLOWEST member — measured at 20s against an unreachable
        host, unbounded against one that accepts and then stalls."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.claim_current_song_for_history = MagicMock(
            return_value=HistoryEntry(guild_id=mock_guild.id, title="x")
        )
        mp.history.add = AsyncMock(side_effect=lambda _e: order.append("history"))
        vc = MagicMock()
        vc.disconnect = AsyncMock(side_effect=lambda **_kw: order.append("disconnect"))
        mock_guild.voice_client = vc

        await music_bot.cleanup(mock_guild)

        assert order == ["disconnect", "history"]

    async def test_nothing_playing_writes_no_history(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        # The helper's default: a teardown with no live song must not invent one.
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        mp.history.add.assert_not_awaited()

    async def test_noop_when_guild_not_in_mps(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        mock_guild.voice_client = None
        await music_bot.cleanup(mock_guild)  # must not raise

    async def test_cancels_player_task_before_disconnect(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """_player must be cancelled before disconnect() so the loop cannot wake up
        and start the next song between voice_client.stop() firing and the loop
        being cancelled (the root cause of the brief-next-song-on-stop bug)."""
        call_order: list[str] = []

        class _AwaitableTask:
            """Minimal awaitable task double: done()=False, cancel() tracked, await=noop."""

            def done(self) -> bool:
                return False

            def cancel(self, msg: Optional[str] = None) -> None:
                call_order.append("cancel")

            def __await__(self) -> Iterator[None]:
                return iter([])  # completes immediately, no exception

        mp = MagicMock()
        mp._prefetch_task = None
        mp._restore_task = None
        mp._player = _AwaitableTask()
        mp.store = None
        mp.retire_np_host_on_stop = AsyncMock()
        mp.claim_current_song_for_history = MagicMock(return_value=None)
        music_bot.mps[mock_guild.id] = mp

        async def _disconnect(**_kw: Any) -> None:
            call_order.append("disconnect")

        mock_guild.voice_client.disconnect = AsyncMock(side_effect=_disconnect)

        await music_bot.cleanup(mock_guild)

        assert call_order.index("cancel") < call_order.index("disconnect"), (
            "player task must be cancelled before voice disconnect"
        )

    async def test_cleanup_claims_the_song_before_it_awaits_the_retire(
        self, music_bot: MusicBot, mock_guild: MagicMock
    ) -> None:
        """claim_current_song_for_history is synchronous by design — it reads the
        song and takes the _skip_history_for marker with no await between. Behind
        retire_player's wait on the place lock, the loop can end this song, record
        it and start the next one inside the window, and the claim then writes a
        play_history row for a song that played a fraction of a second, with a
        fresh played_at that ON CONFLICT will not dedup."""
        order: list[str] = []
        mp = self._make_minimal_mp(music_bot, mock_guild)
        mp.claim_current_song_for_history = MagicMock(
            side_effect=lambda: order.append("claim")
        )

        async def _retire(guild_id: int, mp: Any) -> None:
            order.append("retire")

        music_bot._plays.retire_player = _retire
        mock_guild.voice_client = None

        await music_bot.cleanup(mock_guild)

        assert order == ["claim", "retire"]


class TestVoiceDisconnectContract:
    """Why `cleanup()` passes `force=True`, driven against the pinned discord.py
    rather than a mock of it: `VoiceClient.disconnect` forwards the flag straight
    to the state machine below, and that is where an unforced teardown of an
    unfinished handshake becomes a silent no-op. A version bump that moves this
    has to fail here. See docs/ARCHITECTURE.md#voice-teardown."""

    @staticmethod
    def _abandoned_handshake() -> tuple[VoiceConnectionState, AsyncMock]:
        """A real connection state parked where a cancelled cold-start join leaves
        one: both voice updates in, websocket never finished, so `is_connected()`
        is False.

        `channel` is assigned rather than read off the spec, which lists only
        class attributes. SocketReader.start is patched out because __init__
        starts that thread unconditionally: nothing here feeds it a socket, and
        stopping it afterwards races its own `_end.clear()` into a daemon thread
        parked for the run.
        """
        change_voice_state = AsyncMock()
        guild = MagicMock(spec=discord.Guild)
        guild.id = 924267988138483772
        guild.change_voice_state = change_voice_state
        voice_client = MagicMock(spec=discord.VoiceClient)
        voice_client.channel = MagicMock(spec=discord.VoiceChannel)
        voice_client.channel.id = 925632451882143764
        voice_client.channel.guild = guild

        # The real VoiceClient.guild is a property returning self.channel.guild;
        # two unrelated mock children would make an upstream switch between the
        # two spellings read as a behaviour change.
        voice_client.guild = guild

        with patch("discord.voice_state.SocketReader.start"):
            state = VoiceConnectionState(voice_client)
        state.state = ConnectionFlowState.got_both_voice_updates

        def _answer_the_clear(**_: Any) -> None:
            """The VOICE_STATE_UPDATE Discord answers the clear with, which is what
            the disconnect then blocks on. Scheduled rather than set inline:
            _voice_disconnect clears the event after this call returns."""
            asyncio.get_running_loop().call_soon(state._disconnected.set)

        change_voice_state.side_effect = _answer_the_clear
        # A simulation that stops answering fails the test instead of parking it
        # on discord.py's own 30s default.
        state.timeout = 1.0
        return state, change_voice_state

    async def test_unforced_disconnect_sends_no_clear(self) -> None:
        """The leak: Discord is never told, and the caller's VoiceClient.cleanup()
        then unregisters the one object that could still tell it."""
        state, change_voice_state = self._abandoned_handshake()

        await state.disconnect(force=False, wait=True)

        change_voice_state.assert_not_awaited()

    async def test_forced_disconnect_clears_the_voice_state(self) -> None:
        state, change_voice_state = self._abandoned_handshake()

        await state.disconnect(force=True, wait=True)

        change_voice_state.assert_awaited_once_with(channel=None)
        assert state.state is ConnectionFlowState.disconnected

    async def test_an_unanswered_clear_blocks_until_the_timeout(self) -> None:
        """Why the force is conditional. With no voice state to clear Discord sends
        no VOICE_STATE_UPDATE, and the disconnect blocks on one for the whole of
        `timeout` — 10s after a join attempt, 30s before one — before
        VoiceClient.cleanup() can unregister the client, with the guild's player
        already popped."""
        state, change_voice_state = self._abandoned_handshake()
        change_voice_state.side_effect = None  # Discord has nothing to report
        state.timeout = 0.05

        started = time.monotonic()
        await state.disconnect(force=True, wait=True)
        elapsed = time.monotonic() - started

        assert elapsed >= state.timeout
        change_voice_state.assert_awaited_once_with(channel=None)

    async def test_voice_client_forwards_force_and_unregisters_regardless(
        self,
    ) -> None:
        """The other half of the contract, and what makes the leak permanent rather
        than recoverable: VoiceClient.disconnect hands `force` straight through,
        pins `wait=True`, and calls self.cleanup() whatever the state machine did —
        so an unforced no-op still unregisters the client that could have sent the
        clear. __new__, because __init__ demands PyNaCl and davey."""
        vc = object.__new__(discord.VoiceClient)
        connection = MagicMock()
        connection.disconnect = AsyncMock()
        cleanup = MagicMock()
        # cast: these overwrite bound methods, which the checker goes on reading
        # as the method types rather than the doubles standing in for them. The
        # assertions run against the locals for the same reason.
        vc._connection = connection
        vc.stop = cast(Any, MagicMock())
        vc.cleanup = cast(Any, cleanup)

        await discord.VoiceClient.disconnect(vc, force=False)

        connection.disconnect.assert_awaited_once_with(force=False, wait=True)
        cleanup.assert_called_once()


class TestCogBeforeInvoke:
    async def test_calls_get_mp(self, music_bot: MusicBot, mock_ctx: MagicMock) -> None:
        mock_mp = MagicMock()
        mock_mp.store = None  # skip the channel-persistence branch
        music_bot.get_mp = MagicMock(return_value=mock_mp)
        await music_bot.cog_before_invoke(mock_ctx)
        music_bot.get_mp.assert_called_once_with(mock_ctx)

    async def test_persists_text_channel_when_channel_changes(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        """set_connection is called when the command arrives from a new text channel."""
        old_channel = MagicMock(spec=discord.TextChannel)
        new_channel = MagicMock(spec=discord.TextChannel)
        mock_ctx.channel = new_channel

        store = MagicMock()
        store.set_connection = AsyncMock()

        mp = MagicMock()
        mp.home_channel = old_channel
        mp.store = store
        music_bot.mps[mock_guild.id] = mp
        music_bot.get_mp = MagicMock(return_value=mp)

        vc = MagicMock(spec=discord.VoiceClient)
        vc.channel = MagicMock()
        vc.channel.id = 555
        mock_guild.voice_client = vc

        await music_bot.cog_before_invoke(mock_ctx)

        store.set_connection.assert_awaited_once_with(vc.channel.id, new_channel.id)

    async def test_no_persist_when_channel_unchanged(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        """set_connection is not called when the text channel hasn't changed."""
        channel = MagicMock(spec=discord.TextChannel)
        mock_ctx.channel = channel

        store = MagicMock()
        store.set_connection = AsyncMock()

        mp = MagicMock()
        mp.home_channel = channel  # same object → no change
        mp.store = store
        music_bot.mps[mock_guild.id] = mp
        music_bot.get_mp = MagicMock(return_value=mp)

        await music_bot.cog_before_invoke(mock_ctx)

        store.set_connection.assert_not_awaited()

    async def test_no_persist_when_no_voice_client(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mock_guild: MagicMock
    ) -> None:
        """set_connection is not called when the bot isn't in a voice channel yet."""
        old_channel = MagicMock(spec=discord.TextChannel)
        new_channel = MagicMock(spec=discord.TextChannel)
        mock_ctx.channel = new_channel

        store = MagicMock()
        store.set_connection = AsyncMock()

        mp = MagicMock()
        mp.home_channel = old_channel
        mp.store = store
        music_bot.mps[mock_guild.id] = mp
        music_bot.get_mp = MagicMock(return_value=mp)

        mock_guild.voice_client = None  # not connected yet

        await music_bot.cog_before_invoke(mock_ctx)

        store.set_connection.assert_not_awaited()

    async def test_returns_early_when_guild_is_none(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """cog_before_invoke must not call get_mp (which asserts guild is not None) in a DM."""
        mock_ctx.guild = None
        music_bot.get_mp = MagicMock()
        await music_bot.cog_before_invoke(mock_ctx)
        music_bot.get_mp.assert_not_called()


class TestValidateCommands:
    async def test_raises_command_error_when_not_in_voice(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        mock_ctx.command = MagicMock()
        mock_ctx.command.name = "skip"
        mock_ctx.author.voice = None
        mock_ctx.send = AsyncMock()
        with pytest.raises(commands.CommandError):
            await music_bot.validate_commands(mock_ctx)
        mock_ctx.send.assert_awaited_once()

    async def test_a_refusal_hands_back_the_cooldown_prepare_charged(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """discord.py's prepare() charges cooldowns before before-invoke hooks, so a
        -rs from outside voice spent -restart's one guild token and locked the whole
        guild out for five seconds. Against the real command's real bucket."""
        mock_ctx.voice_client = None
        mock_ctx.author.voice = None
        mock_ctx.send = AsyncMock()
        mock_ctx.command = MusicBot.restart
        charged = MusicBot.restart._buckets.get_bucket(mock_ctx)
        assert charged is not None
        charged.update_rate_limit()  # what prepare() did
        assert charged.get_tokens() == 0

        with pytest.raises(commands.CommandError):
            await music_bot.validate_commands(mock_ctx)

        assert charged.get_tokens() == 1

    async def test_passes_when_member_in_voice(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        mock_ctx.command = MagicMock()
        mock_ctx.command.name = "play"
        # mock_ctx.author has voice set by conftest
        await music_bot.validate_commands(mock_ctx)  # must not raise


class TestMaxConcurrencyNotice:
    async def test_reports_already_running(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.command = MagicMock()
        mock_ctx.command.name = "ping"
        await music_bot.cog_command_error(
            mock_ctx, commands.MaxConcurrencyReached(1, commands.BucketType.guild)
        )
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "already running" in embed.description
        assert "ping" in embed.description

    async def test_a_cooldown_says_how_long_is_left(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """This arm is the only place a user learns why they were refused. Deleting
        it falls through to the generic handler, and zeroing retry_after reads as
        "try again now". It names the command: -analytics and -restart both carry a
        cooldown, and an unnamed refusal does not say which one it answers."""
        mock_ctx.command = MagicMock()
        mock_ctx.command.name = "analytics"
        await music_bot.cog_command_error(
            mock_ctx,
            commands.CommandOnCooldown(
                commands.Cooldown(1, 30.0), 12.0, commands.BucketType.guild
            ),
        )
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "12" in embed.description
        assert "analytics" in embed.description


def _running(cog: MusicBot, coro_name: str) -> bool:
    """True when `cog` has a tracked background task running that coroutine.

    Tests that used to count `_restore_tasks` broke whenever a new fire-and-forget
    task was added, for a reason they had no opinion about. Naming the coroutine
    keeps the assertion about the thing under test.
    """
    return any(coro_name in repr(t.get_coro()) for t in cog._restore_tasks)


class TestCogUnloadReleasesSpotify:
    """The Spotify client's session lives for the life of the process, so the
    cog's unload is the only thing that releases it."""

    async def test_cog_unload_closes_the_spotify_session(
        self, music_bot: MusicBot
    ) -> None:
        """Nothing else asserts this: the conftest fixture closes stray sessions
        after every test, so dropping the call from cog_unload leaves the whole
        suite green."""
        music_bot._restore_tasks = set()
        await music_bot.cog_unload()
        cast(Any, music_bot.spotify).aclose.assert_awaited_once()

    async def test_a_failing_step_does_not_skip_the_ones_after_it(
        self, music_bot: MusicBot
    ) -> None:
        """Cog._eject only logs what this raises and BotBase.close swallows that,
        so an unguarded early failure would silently skip every later step and
        nothing would say so — the same shape that once made a hung Postgres
        permanently skip the rest of MusicBotApp.close()."""
        music_bot._restore_tasks = set()
        music_bot.debug_settings = MagicMock()
        music_bot.debug_settings.aclose = AsyncMock(side_effect=OSError("boom"))

        with patch.object(
            debug_mode, "close_prometheus_session", new=AsyncMock()
        ) as prom:
            await music_bot.cog_unload()  # must not raise

        prom.assert_awaited_once()
        cast(Any, music_bot.spotify).aclose.assert_awaited_once()

    async def test_cog_unload_skips_a_disabled_spotify(
        self, music_bot: MusicBot
    ) -> None:
        """The shipping default: no credentials means `spotify` is None, and the
        unload must not raise on the guard that exists for exactly that case."""
        music_bot.spotify = None
        music_bot._restore_tasks = set()
        await music_bot.cog_unload()  # must not raise


class TestCogLoadSpotifyValidation:
    """cog_load spawns the credential probe as a background task so startup is
    never blocked, and the probe resolves spotify_status without ever raising."""

    async def test_no_op_when_spotify_disabled(self, music_bot: MusicBot) -> None:
        music_bot.spotify = None
        music_bot.spotify_status = SpotifyStatus.DISABLED
        music_bot._restore_tasks = set()
        await music_bot.cog_load()
        assert music_bot.spotify_status is SpotifyStatus.DISABLED
        assert not _running(music_bot, "_validate_spotify_credentials")

    async def test_cog_load_spawns_probe_without_blocking(
        self, music_bot: MusicBot
    ) -> None:
        """cog_load returns immediately (leaving status enabled) and the probe
        runs as a tracked background task, not inline."""
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.validate = AsyncMock(return_value=None)
        music_bot.spotify_status = SpotifyStatus.ENABLED
        music_bot._restore_tasks = set()

        await music_bot.cog_load()
        # Spawned, not awaited. Named rather than counted: cog_load also spawns
        # the per-guild config hydration, and a bare count would make this test
        # fail for a reason it does not care about.
        assert _running(music_bot, "_validate_spotify_credentials")

        await asyncio.gather(*music_bot._restore_tasks)  # let the probe finish
        music_bot.spotify.validate.assert_awaited_once()
        assert music_bot.spotify_status is SpotifyStatus.ENABLED

    async def test_cog_load_warms_the_timezone_index_off_the_loop(
        self, music_bot: MusicBot
    ) -> None:
        """The first -settings timezone would otherwise build the index, a walk
        of the tz database, on the event loop."""
        music_bot.spotify = None
        music_bot._restore_tasks = set()
        warm = MagicMock()
        with (
            patch("src.musicbot.settings_registry.warm_timezones", warm),
            patch("src.musicbot.asyncio.to_thread", wraps=asyncio.to_thread) as hop,
        ):
            await music_bot.cog_load()
            await asyncio.gather(*music_bot._restore_tasks)
        hop.assert_called_once_with(warm)
        warm.assert_called_once_with()

    async def test_valid_credentials_stay_enabled(self, music_bot: MusicBot) -> None:
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.validate = AsyncMock(return_value=None)
        music_bot.spotify_status = SpotifyStatus.ENABLED
        await music_bot._validate_spotify_credentials()
        music_bot.spotify.validate.assert_awaited_once()
        assert music_bot.spotify_status is SpotifyStatus.ENABLED

    async def test_auth_error_flips_to_invalid(self, music_bot: MusicBot) -> None:
        """Only an authentication rejection disables Spotify."""
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.validate = AsyncMock(side_effect=SpotifyAuthError(400))
        music_bot.spotify_status = SpotifyStatus.ENABLED
        await music_bot._validate_spotify_credentials()  # must not raise
        assert music_bot.spotify_status is SpotifyStatus.INVALID

    async def test_network_error_leaves_enabled(self, music_bot: MusicBot) -> None:
        """A non-auth failure is inconclusive: Spotify stays enabled."""
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.validate = AsyncMock(
            side_effect=OSError("connection refused")
        )
        music_bot.spotify_status = SpotifyStatus.ENABLED
        await music_bot._validate_spotify_credentials()  # must not raise
        assert music_bot.spotify_status is SpotifyStatus.ENABLED

    async def test_timeout_leaves_enabled(self, music_bot: MusicBot) -> None:
        """A probe timeout is inconclusive (not an auth rejection): stays enabled."""
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.validate = AsyncMock(side_effect=asyncio.TimeoutError)
        music_bot.spotify_status = SpotifyStatus.ENABLED
        await music_bot._validate_spotify_credentials()  # must not raise
        assert music_bot.spotify_status is SpotifyStatus.ENABLED


class TestSetup:
    @pytest.fixture(autouse=True)
    def _spotify_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPOTIFY_CLIENT_ID", "x")
        monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "y")

    async def test_adds_music_bot_cog(self) -> None:
        from src.musicbot import setup

        mock_bot = AsyncMock()
        await setup(mock_bot)
        mock_bot.add_cog.assert_awaited_once()
