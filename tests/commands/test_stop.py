"""Tests for `-stop` (src/commands/stop.py)."""

from unittest.mock import AsyncMock, MagicMock

import discord

from src.musicbot import MusicBot
from tests.helpers import command_callback, mocked


class TestStopCommand:
    async def test_it_reacts_and_cleans_up_without_stopping_the_song_itself(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """voice_client.stop() triggers the after callback and gives the playback
        loop a window to start the next song: cleanup() owns the whole teardown."""
        music_bot.cleanup = AsyncMock()
        vc = MagicMock(spec=discord.VoiceClient, guild=mock_ctx.guild)
        mocked(music_bot.bot).voice_clients = [vc]

        await command_callback(MusicBot.stop)(music_bot, mock_ctx)

        mock_ctx.message.add_reaction.assert_awaited_once_with("👋")
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        vc.stop.assert_not_called()

    async def test_stop_noop_when_no_voice_client(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        music_bot.cleanup = AsyncMock()
        mocked(music_bot.bot).voice_clients = []
        await command_callback(MusicBot.stop)(music_bot, mock_ctx)
        music_bot.cleanup.assert_not_awaited()
