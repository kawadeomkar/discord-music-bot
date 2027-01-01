"""Tests for `-debug` (src/commands/debug.py): the card, the
toggle and the inputs it gathers off the cog."""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from src import debug, settings_card
from src.commands import debug as debug_cmd
from src.guild_state import GuildConfig
from src.settings import BotSettings
from src.musicbot import (
    MusicBot,
)
from tests.helpers import (
    command_callback,
)


@pytest.fixture(autouse=True)
def _short_cpu_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every operator snapshot sleeps this long."""
    monkeypatch.setattr(debug, "_CPU_WINDOW_SECS", 0.02)


class TestDebugCommand:
    """The `-debug` command surface: toggle semantics, per-guild scoping, and the
    argument grammar. What the snapshot RENDERS is tests/test_debug.py's job."""

    async def test_status_sends_the_snapshot(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """channel.send, not ctx.send: the snapshot is a live-edited dashboard now,
        and an edit loop must not own the Now Playing host."""
        mock_ctx.guild.voice_client = None
        await command_callback(MusicBot.debug)(music_bot, mock_ctx)
        mock_ctx.channel.send.assert_awaited_once()
        embed = mock_ctx.channel.send.call_args.kwargs["embeds"][0]
        assert embed.title == "🐞 Debug snapshot"

    async def test_enable_then_disable_round_trips(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        guild_id = mock_ctx.guild.id
        assert music_bot.debug_settings.enabled(guild_id) is False
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        assert music_bot.debug_settings.enabled(guild_id) is True
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--disable")
        assert music_bot.debug_settings.enabled(guild_id) is False

    async def test_toggle_is_scoped_to_the_invoking_guild(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Per-guild is the blast-radius containment behind the Manage Server gate:
        an enable typed in one server must not decorate another's replies."""
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is True
        assert music_bot.debug_settings.enabled(424242424242424242) is False

    async def test_env_default_applies_where_no_override_exists(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The stored value is tri-state: a plain bool cannot tell "never chose"
        from "chose off", so the host default would drag this guild back on."""
        music_bot.debug_settings._default = True
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is True
        assert music_bot.debug_settings.enabled(None) is True
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--disable")
        # The override wins over the default, and only for this guild.
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is False
        assert music_bot.debug_settings.enabled(424242424242424242) is True

    async def test_dm_toggle_explains_the_scope_instead_of_toggling(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.guild = None
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        embed = mock_ctx.send.call_args[1]["embed"]
        assert "per server" in embed.description
        assert music_bot.debug_settings._overrides == {}

    async def test_dm_status_still_renders(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.guild = None
        await command_callback(MusicBot.debug)(music_bot, mock_ctx)
        embed = mock_ctx.channel.send.call_args.kwargs["embeds"][0]
        assert embed.title == "🐞 Debug snapshot"

    async def test_bad_argument_answers_with_usage(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="enable")
        embed = mock_ctx.send.call_args[1]["embed"]
        assert "--enable" in embed.description
        assert music_bot.debug_settings._overrides == {}

    async def test_collection_failure_becomes_an_error_embed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The command body's try/except → _command_error, like every other
        command: a broken snapshot must not surface as a silent no-reply."""
        with patch(
            "src.commands.debug.run_debug_dashboard", side_effect=RuntimeError("boom")
        ):
            await command_callback(MusicBot.debug)(music_bot, mock_ctx)
        # The failure reply still goes through ctx.send — _command_error is not a
        # dashboard, so it keeps the ordinary NP-host-aware path.
        embed = mock_ctx.send.call_args[1]["embed"]
        assert embed.title == "Command failed"


class TestDebugTogglePermission:
    """Reading `-debug` is open to everyone; WRITING the toggle is not. It is
    guild-wide and every member sees the result on every reply."""

    @staticmethod
    def _plain_member(mock_ctx: MagicMock) -> None:
        mock_ctx.author.guild_permissions.manage_guild = False
        mock_ctx.bot.is_owner = AsyncMock(return_value=False)

    async def test_a_member_without_manage_server_cannot_toggle(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._plain_member(mock_ctx)
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        assert music_bot.debug_settings._overrides == {}
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is False
        assert "Manage Server" in mock_ctx.send.call_args[1]["embed"].description

    async def test_a_plain_member_cannot_turn_it_OFF_either(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Both directions: a member who could disable it could also hide a
        moderator's deliberate enable."""
        music_bot.debug_settings._overrides[mock_ctx.guild.id] = True
        self._plain_member(mock_ctx)
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--disable")
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is True

    async def test_manage_server_may_toggle(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.author.guild_permissions.manage_guild = True
        mock_ctx.bot.is_owner = AsyncMock(return_value=False)
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is True

    async def test_the_bot_owner_may_toggle_without_manage_server(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.author.guild_permissions.manage_guild = False
        mock_ctx.bot.is_owner = AsyncMock(return_value=True)
        await command_callback(MusicBot.debug)(music_bot, mock_ctx, arg="--enable")
        assert music_bot.debug_settings.enabled(mock_ctx.guild.id) is True

    async def test_reading_the_snapshot_stays_open_to_a_plain_member(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._plain_member(mock_ctx)
        mock_ctx.guild.voice_client = None
        await command_callback(MusicBot.debug)(music_bot, mock_ctx)
        embed = mock_ctx.channel.send.call_args.kwargs["embeds"][0]
        assert embed.title == "🐞 Debug snapshot"


class TestDebugInputs:
    """What the cog HANDS the snapshot. Everything the renderer shows is decided
    here, including who is allowed to see it."""

    async def test_reports_the_cogs_actual_state(
        self, music_bot: MusicBot, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        guild_id = mock_ctx.guild.id
        player = MagicMock()
        music_bot.mps = {guild_id: player, 999: MagicMock()}
        music_bot.redis = fake_redis
        music_bot.debug_settings._overrides[guild_id] = True

        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)

        assert inputs.debug_enabled is True
        assert inputs.debug_source == "saved here"
        assert inputs.players == 2
        assert inputs.player is player
        assert inputs.redis is fake_redis
        assert inputs.store is not None and inputs.store.guild_id == guild_id

    async def test_a_guild_with_no_override_is_not_marked_overridden(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        assert inputs.debug_source == "host default"

    async def test_operator_follows_is_owner(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.bot.is_owner = AsyncMock(return_value=True)
        assert (await debug_cmd.build_inputs(mock_ctx, cog=music_bot)).operator is True
        mock_ctx.bot.is_owner = AsyncMock(return_value=False)
        assert (await debug_cmd.build_inputs(mock_ctx, cog=music_bot)).operator is False

    async def test_an_unreachable_owner_check_denies_rather_than_discloses(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """is_owner() RAISES when application_info() fails — it does not return
        False. A diagnostic must not open up because Discord blinked."""
        mock_ctx.bot.is_owner = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "boom")
        )
        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        assert inputs.operator is False
        assert inputs.default_password is None

    @pytest.mark.parametrize("using_default", [True, False])
    async def test_a_non_owner_gets_no_password_row_in_either_state(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        using_default: bool,
    ) -> None:
        """Symmetry is the point. Suppressing only the True case makes the row's
        ABSENCE the answer: no row + archive on == the compose default is in use."""
        monkeypatch.setattr(
            "src.commands.debug.using_default_postgres_password", lambda: using_default
        )
        monkeypatch.setattr("src.commands.debug.history_archive_enabled", lambda: True)
        mock_ctx.bot.is_owner = AsyncMock(return_value=False)
        assert (
            await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        ).default_password is None

    async def test_an_owner_gets_the_password_row(
        self, music_bot: MusicBot, mock_ctx: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "src.commands.debug.using_default_postgres_password", lambda: True
        )
        monkeypatch.setattr("src.commands.debug.history_archive_enabled", lambda: True)
        mock_ctx.bot.is_owner = AsyncMock(return_value=True)
        assert (
            await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        ).default_password is True

    async def test_a_dm_has_no_guild_scoped_state(
        self, music_bot: MusicBot, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        mock_ctx.guild = None
        music_bot.redis = fake_redis
        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        assert inputs.player is None
        assert inputs.store is None
        assert inputs.debug_source == "host default"
        assert inputs.settings == ()

    async def test_the_settings_rows_are_this_servers_cached_values(
        self, music_bot: MusicBot, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        guild_id = mock_ctx.guild.id
        music_bot.redis = fake_redis
        await music_bot.guild_settings.hydrate([guild_id, 999])
        await music_bot.guild_settings.write(guild_id, GuildConfig(volume=0.5))
        await music_bot.guild_settings.write(999, GuildConfig(loudness="peak"))

        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)

        changed = {
            spec.key: shown
            for spec, shown in inputs.settings
            if shown.source != settings_card.DEFAULT
        }
        assert changed == {
            "volume": settings_card.Shown(value=50, source=settings_card.SET_HERE)
        }
        assert inputs.settings_read is True

    async def test_unread_bot_settings_reach_the_inputs(
        self, music_bot: MusicBot, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        bot = cast(Any, music_bot.bot)
        bot.application_id = 1
        bot.bot_settings = BotSettings(bot, redis=fake_redis, ignore_stored=False)
        assert (
            await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        ).bot_unread is True
        await bot.bot_settings.hydrate()
        assert (
            await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        ).bot_unread is False

    async def test_an_unsaved_write_carries_its_mark(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """No Redis: the write applies in memory only, and the cache was never read."""
        await music_bot.guild_settings.write(
            mock_ctx.guild.id, GuildConfig(alone_timeout_secs=30.0)
        )
        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        shown = {spec.key: shown for spec, shown in inputs.settings}
        assert shown["alone-timeout"] == settings_card.Shown(
            value=30.0, source=settings_card.NOT_SAVED
        )
        assert inputs.settings_read is False


class TestDebugObservesWithoutCreating:
    """debug.py's module docstring promises OBSERVATION-ONLY. cog_before_invoke
    calls get_mp(), which CREATES a player — so -debug has to be exempt, or the
    snapshot reports a player it manufactured and starts a restore on an idle guild."""

    async def test_the_real_command_carries_the_flag(self) -> None:
        """The exemption is driven off extras, so the flag has to be ON the command.
        Asserting it here rather than restating the literal keeps the test from
        passing on a command that lost it."""
        assert MusicBot.debug.extras.get("skips_player_setup") is True
        assert MusicBot.play.extras.get("skips_player_setup") is None

    async def test_analytics_carries_the_flag_too(self) -> None:
        """-analytics reads the archive and never touches voice. Without the flag
        cog_before_invoke builds a player for it, which starts _restore_state() and
        then parks on the 300s gate before tearing itself down — observed in the
        deployed bot as a gate timeout logged under command=analytics."""
        assert MusicBot.analytics.extras.get("skips_player_setup") is True

    @pytest.mark.parametrize(
        "command",
        [MusicBot.debug, MusicBot.analytics, MusicBot.settings],
        ids=lambda c: c.name,
    )
    async def test_a_flagged_command_does_not_create_a_player(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        command: commands.Command[Any, ..., Any],
    ) -> None:
        """The command's own extras, never a literal: the flag is a string key, so
        a literal stays green when only the read site or only the set sites move."""
        mock_ctx.command.extras = dict(command.extras)
        mock_ctx.guild.voice_client = None
        music_bot.get_mp = MagicMock()
        await music_bot.cog_before_invoke(mock_ctx)
        music_bot.get_mp.assert_not_called()

    async def test_other_commands_still_get_their_player(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.command.extras = {}
        mock_ctx.guild.voice_client = None
        music_bot.get_mp = MagicMock()
        await music_bot.cog_before_invoke(mock_ctx)
        music_bot.get_mp.assert_called_once()

    async def test_an_idle_guild_reports_no_player(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The observable consequence: `player no` is reachable. It was not before
        — get_mp() had always populated mps by the time the snapshot read it."""
        music_bot.mps = {}
        inputs = await debug_cmd.build_inputs(mock_ctx, cog=music_bot)
        assert inputs.player is None
        assert inputs.players == 0
