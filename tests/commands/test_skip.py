"""Tests for `-skip` (src/commands/skip.py)."""

from typing import Optional, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.musicbot import MusicBot
from src.musicplayer import MusicPlayer
from src.youtube import YTDL
from tests.helpers import command_callback, paused_vc, playing_vc


def _mp(song: Optional[MagicMock] = None) -> MagicMock:
    # spec'd: a bare MagicMock invents note_deliberate_stop, so renaming the real
    # method would leave these green while -skip silently stopped marking.
    # stop_live and stop_if_live are the real ones; unpark_live and still_live are
    # spec'd mocks, the second answering truthy.
    mp = MagicMock(spec=MusicPlayer)
    mp.current_song = song
    mp.stop_if_live = MagicMock(
        side_effect=lambda song, vc: MusicPlayer.stop_if_live(mp, song, vc)
    )

    async def stop_live(song: object, vc: discord.VoiceClient) -> bool:
        return await MusicPlayer.stop_live(mp, cast(YTDL, song), vc)

    mp.stop_live = AsyncMock(side_effect=stop_live)
    return mp


def _song() -> MagicMock:
    return MagicMock(title="Paused Song", position_secs=83.4)


async def _skip(
    music_bot: MusicBot,
    mock_ctx: MagicMock,
    vc: Optional[MagicMock],
    mp: Optional[MagicMock] = None,
) -> None:
    """-skip with `mp` registered in `mps`, which is where the command reads it."""
    if mp is not None:
        music_bot.mps[mock_ctx.guild.id] = mp
    mock_ctx.voice_client = vc
    await command_callback(MusicBot.skip)(music_bot, mock_ctx)


class TestSkipCommand:
    async def test_marks_the_stop_as_deliberate_before_stopping(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A skip inside ffmpeg's startup window is byte for byte what a stream whose
        host never answered looks like; without the marker the player drops the cached
        URL of a perfectly good song. Marked BEFORE vc.stop(), which fires `after`
        immediately. Unparked before both: a restart re-queues whatever is parked, so
        a crash between the stop and the loop's own unpark would play it again."""
        order: list[str] = []
        mp = _mp(_song())
        playing = mp.current_song
        mp.unpark_live = AsyncMock(side_effect=lambda song: order.append("unpark"))
        mp.note_deliberate_stop = MagicMock(side_effect=lambda: order.append("mark"))
        vc = playing_vc(mock_ctx)
        vc.stop.side_effect = lambda: order.append("stop")

        await _skip(music_bot, mock_ctx, vc, mp)

        assert order == ["unpark", "mark", "stop"]
        mp.unpark_live.assert_awaited_once_with(playing)
        mock_ctx.message.add_reaction.assert_awaited_once_with("⏭")
        # An ordinary skip is self-evident: the music changes.
        mock_ctx.send.assert_not_awaited()

    @pytest.mark.parametrize("make_vc", [playing_vc, paused_vc])
    async def test_a_player_with_no_song_still_stops(
        self, music_bot: MusicBot, mock_ctx: MagicMock, make_vc: MagicMock
    ) -> None:
        """Nothing names the song to unpark or report, so the stop goes straight
        through."""
        order: list[str] = []
        mp = _mp()
        mp.note_deliberate_stop = MagicMock(side_effect=lambda: order.append("mark"))
        vc = make_vc(mock_ctx)
        vc.stop.side_effect = lambda: order.append("stop")

        await _skip(music_bot, mock_ctx, vc, mp)

        assert order == ["mark", "stop"]
        mp.unpark_live.assert_not_awaited()
        mock_ctx.send.assert_not_awaited()

    async def test_skip_without_a_player_still_stops(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Read from mps, never get_mp(): constructing a player here would start a
        playback loop as a side effect of stopping a song."""
        vc = playing_vc(mock_ctx)

        await _skip(music_bot, mock_ctx, vc)

        vc.stop.assert_called_once()
        assert mock_ctx.guild.id not in music_bot.mps

    async def test_noop_when_neither_playing_nor_paused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        vc = playing_vc(mock_ctx)
        vc.is_playing.return_value = False

        await _skip(music_bot, mock_ctx, vc)

        vc.stop.assert_not_called()
        mock_ctx.send.assert_not_awaited()

    async def test_paused_skip_sends_notice_naming_song_and_position(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A paused song makes no sound, so stopping it gives no audible cue that the
        command did anything; and is_playing() is False while paused, so gating on it
        alone made -skip a no-op. The loop's song-end bookkeeping clears current_song,
        so the title is read before the stop."""
        mp = _mp(_song())
        vc = paused_vc(mock_ctx)
        vc.stop.side_effect = lambda: setattr(mp, "current_song", None)

        await _skip(music_bot, mock_ctx, vc, mp)

        vc.stop.assert_called_once()
        mock_ctx.message.add_reaction.assert_awaited_once_with("⏭")
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "Paused Song" in embed.description
        assert "1:23" in embed.description  # frozen position, not 83.4

    async def test_paused_skip_shows_a_link_in_the_title_as_text(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Whoever uploaded the song wrote its title, and an embed description
        renders markdown: unescaped, the title becomes a link or styles the line."""
        song = _song()
        song.title = "[Free](https://evil.example) `x` **loud**"
        mp = _mp(song)

        await _skip(music_bot, mock_ctx, paused_vc(mock_ctx), mp)

        assert mock_ctx.send.await_args.kwargs["embed"].description == (
            r"⏭ Skipped **(Free)(https://evil.example) 'x' \*\*loud\*\*** — was paused at "
            "`1:23`."
        )

    async def test_noop_when_no_voice_client(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The isinstance guard: a None/partial voice client must not reach
        is_playing()/is_paused()."""
        await _skip(music_bot, mock_ctx, None)
        mock_ctx.send.assert_not_awaited()

    async def test_reports_error_when_stop_raises(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        vc = playing_vc(mock_ctx)
        vc.stop.side_effect = RuntimeError("voice gone")
        music_bot._command_error = AsyncMock()

        await _skip(music_bot, mock_ctx, vc)

        music_bot._command_error.assert_awaited_once()
