"""Tests for `-pause` (src/commands/pause.py)."""

from collections.abc import Callable
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.commands._common import NOTHING_PLAYING
from src.musicbot import MusicBot
from tests.helpers import command_callback, connected_vc, paused_vc, playing_vc


async def _pause(music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
    mp = MagicMock(pause=AsyncMock(), repin_now_playing=AsyncMock(return_value=True))
    music_bot.get_mp = MagicMock(return_value=mp)
    await command_callback(MusicBot.pause)(music_bot, mock_ctx)
    return mp


class TestPauseCommand:
    async def test_pauses_reacts_and_repins(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The paused card credits the pause, so the author has to reach pause(). It
        rides in the block: a ctx.send with no embed of its own would host the block
        on a response that strip-edits back to blank."""
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = await _pause(music_bot, mock_ctx)
        mp.pause.assert_awaited_once_with(mock_ctx.voice_client, by=mock_ctx.author)
        mock_ctx.message.add_reaction.assert_awaited_once_with("⏸️")
        mp.repin_now_playing.assert_awaited_once()
        mock_ctx.send.assert_not_awaited()

    @pytest.mark.parametrize(
        "make_vc, said",
        [
            (None, NOTHING_PLAYING),
            (connected_vc, NOTHING_PLAYING),
            # Not "no song is playing": a paused song is loaded and resumable.
            (paused_vc, "Already paused — `-resume` to carry on."),
        ],
        ids=["no-voice", "idle", "already-paused"],
    )
    async def test_a_notice_when_there_is_nothing_to_pause(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        make_vc: Optional[Callable[..., MagicMock]],
        said: str,
    ) -> None:
        mock_ctx.voice_client = make_vc(mock_ctx) if make_vc else None
        mp = await _pause(music_bot, mock_ctx)
        mp.pause.assert_not_awaited()
        assert mock_ctx.send.await_args.kwargs["embed"].description == said
