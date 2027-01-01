"""Tests for `-now` (src/commands/now.py)."""

from collections.abc import Callable
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.commands._common import NOTHING_PLAYING
from src.musicbot import MusicBot
from tests.helpers import command_callback, connected_vc, paused_vc, playing_vc


class TestNowCommand:
    @pytest.fixture
    def mp(self, music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
        """A player with a live song, asked from its own home channel."""
        mp = MagicMock()
        mp.home_channel = mock_ctx.channel
        mp.play_message = None
        mp.repin_now_playing = AsyncMock(return_value=True)
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.voice_client = playing_vc(mock_ctx)
        return mp

    @pytest.mark.parametrize("make_vc", [playing_vc, paused_vc])
    async def test_repins_the_live_block(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        mp: MagicMock,
        make_vc: Callable[..., MagicMock],
    ) -> None:
        """-now re-hosts the live NP block at the bottom of the channel (the old host
        is retired) instead of sending a static snapshot embed, paused or not."""
        mock_ctx.voice_client = make_vc(mock_ctx)
        await command_callback(MusicBot.now)(music_bot, mock_ctx)
        mp.repin_now_playing.assert_awaited_once()
        mock_ctx.send.assert_not_awaited()

    async def test_cross_channel_sends_static_embed_where_invoked(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mp: MagicMock
    ) -> None:
        """-now from a channel other than the player's home channel must
        answer THERE with a static snapshot — the host never leaves home, so
        repinning would leave the invoking channel with no response at all."""
        mp.home_channel = MagicMock()  # distinct from ctx.channel → distinct .id
        static = discord.Embed(title="NP snapshot")
        mp.now_playing_snapshot = MagicMock(return_value=static)

        await command_callback(MusicBot.now)(music_bot, mock_ctx)
        mp.repin_now_playing.assert_not_awaited()
        mp.now_playing_snapshot.assert_called_once_with(mp.current_song)
        mock_ctx.send.assert_awaited_once_with(embed=static)

    async def test_falls_back_when_repin_reports_no_song(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mp: MagicMock
    ) -> None:
        """The song can end between the liveness check and the repin —
        repin_now_playing() returns False and -now must still respond
        instead of silently doing nothing."""
        mp.repin_now_playing = AsyncMock(return_value=False)
        await command_callback(MusicBot.now)(music_bot, mock_ctx)
        mp.repin_now_playing.assert_awaited_once()
        assert mock_ctx.send.await_args.kwargs["embed"].description == NOTHING_PLAYING

    @pytest.mark.parametrize("live_song", [True, False])
    @pytest.mark.parametrize("make_vc", [None, connected_vc])
    async def test_sends_not_playing_when_no_song(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        mp: MagicMock,
        make_vc: Optional[Callable[..., MagicMock]],
        live_song: bool,
    ) -> None:
        """After a song finishes, loop() nulls both current_song and play_message —
        the recovery snapshot must not serve the finished song's embed. A song still
        set with nothing playing in voice reads the same."""
        mock_ctx.voice_client = make_vc(mock_ctx) if make_vc else None
        if not live_song:
            mp.current_song = None
        await command_callback(MusicBot.now)(music_bot, mock_ctx)
        assert mock_ctx.send.await_args.kwargs["embed"].description == NOTHING_PLAYING

    async def test_sends_restored_snapshot_during_recovery_window(
        self, music_bot: MusicBot, mock_ctx: MagicMock, mp: MagicMock
    ) -> None:
        """current_song isn't live yet (crash-recovery window), but a
        now-playing snapshot survived the restart via play_message."""
        mock_ctx.voice_client = None
        mp.current_song = None
        mp.play_message = discord.Embed(title="Now Playing")
        await command_callback(MusicBot.now)(music_bot, mock_ctx)
        mock_ctx.send.assert_awaited_once_with(embed=mp.play_message)
