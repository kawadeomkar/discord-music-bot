"""Tests for `-queue` (src/commands/queue.py)."""

from unittest.mock import MagicMock

import discord

from src.musicbot import MusicBot
from tests.helpers import command_callback


async def test_sends_the_players_queue_embed(
    music_bot: MusicBot, mock_ctx: MagicMock
) -> None:
    embed = discord.Embed(title="Queue")
    music_bot.get_mp = MagicMock(
        return_value=MagicMock(queue_embed=MagicMock(return_value=embed))
    )

    await command_callback(MusicBot.queue)(music_bot, mock_ctx)

    mock_ctx.send.assert_awaited_once_with(embed=embed)
