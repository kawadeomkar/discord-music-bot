"""Tests for `-jump` (src/commands/jump.py)."""

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.guild_queue import RemoveOutcome
from src.musicbot import MusicBot
from src.musicplayer import MusicPlayer
from src.queue_item import QueueObject
from src.youtube import YTDL
from tests.helpers import command_callback, recording_span


def _song(n: int) -> QueueObject:
    return QueueObject(
        webpage_url=f"https://yt.com/v={n}", title=f"Song {n}", requester=MagicMock()
    )


def _vc(*, playing: bool = True, paused: bool = False) -> discord.VoiceClient:
    vc = object.__new__(discord.VoiceClient)
    vc.is_playing = MagicMock(return_value=playing)
    vc.is_paused = MagicMock(return_value=paused)
    vc.stop = MagicMock()
    return vc


def _mp(outcome: RemoveOutcome, *, size: int = 5, live: bool = True) -> MagicMock:
    # spec'd: a bare MagicMock invents still_live and queue_remove_positions, so a
    # rename would leave these green. stop_live and stop_if_live are the real ones
    # over still_live; unpark_live is the spec'd AsyncMock.
    mp = MagicMock(spec=MusicPlayer)
    mp.current_song = MagicMock(title="Playing")
    mp.wait_for_restore = AsyncMock(return_value=True)
    mp.queue_remove_positions = AsyncMock(return_value=outcome)
    mp.queue = MagicMock()
    mp.queue.display_size = MagicMock(return_value=size)
    mp.still_live = MagicMock(return_value=live)
    mp.stop_if_live = MagicMock(
        side_effect=lambda song, vc: MusicPlayer.stop_if_live(mp, song, vc)
    )

    async def stop_live(song: object, vc: discord.VoiceClient) -> bool:
        return await MusicPlayer.stop_live(mp, cast(YTDL, song), vc)

    mp.stop_live = AsyncMock(side_effect=stop_live)
    return mp


async def _jump(
    music_bot: MusicBot,
    mock_ctx: MagicMock,
    position: str | None,
    *,
    mp: MagicMock | None,
    vc: discord.VoiceClient | None = None,
) -> discord.VoiceClient:
    if mp is None:
        music_bot.mps.pop(mock_ctx.guild.id, None)
    else:
        music_bot.mps[mock_ctx.guild.id] = mp
    vc = vc or _vc()
    mock_ctx.voice_client = vc
    await command_callback(MusicBot.jump)(music_bot, mock_ctx, position)
    return vc


def _reply(mock_ctx: MagicMock) -> discord.Embed:
    return mock_ctx.send.await_args.kwargs["embed"]


class TestJump:
    async def test_drops_the_songs_before_the_position_and_skips(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(
            RemoveOutcome(
                removed=[_song(1), _song(2)], positions=[1, 2], target=_song(3)
            ),
        )

        vc = await _jump(music_bot, mock_ctx, "3", mp=mp)

        positions = mp.queue_remove_positions.await_args
        assert list(positions.args[0]) == [1, 2]
        assert positions.kwargs == {"through": 3}
        vc.stop.assert_called_once()  # pyright: ignore[reportAttributeAccessIssue]
        reply = _reply(mock_ctx)
        assert reply.description == (
            "⏭ Skipped **Playing** and 2 queued songs — **Song 3** plays now."
        )
        assert [(f.name, f.value) for f in reply.fields] == [
            ("Removed from the queue", "#1: Song 1\n#2: Song 2")
        ]

    async def test_marks_the_stop_as_deliberate_before_stopping(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The same stop -skip issues: unmarked, a jump inside ffmpeg's startup
        window reads as a dead stream and drops a good cached URL."""
        order: list[str] = []
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=_song(1)))
        mp.note_deliberate_stop = MagicMock(side_effect=lambda: order.append("mark"))
        vc = _vc()
        vc.stop = MagicMock(side_effect=lambda: order.append("stop"))

        await _jump(music_bot, mock_ctx, "1", mp=mp, vc=vc)

        assert order == ["mark", "stop"]

    async def test_unparks_the_song_before_stopping_it(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A restart re-queues whatever is parked, so a crash between the stop and
        the loop's own unpark would play the skipped song again."""
        order: list[str] = []
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=_song(1)))
        playing = mp.current_song
        mp.unpark_live = AsyncMock(side_effect=lambda song: order.append("unpark"))
        vc = _vc()
        vc.stop = MagicMock(side_effect=lambda: order.append("stop"))

        await _jump(music_bot, mock_ctx, "1", mp=mp, vc=vc)

        assert order == ["unpark", "stop"]
        mp.unpark_live.assert_awaited_once_with(playing)

    async def test_jump_1_skips_and_removes_nothing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=_song(1)))

        vc = await _jump(music_bot, mock_ctx, "1", mp=mp)

        assert list(mp.queue_remove_positions.await_args.args[0]) == []
        vc.stop.assert_called_once()  # pyright: ignore[reportAttributeAccessIssue]
        reply = _reply(mock_ctx)
        assert reply.description == "⏭ Skipped **Playing** — **Song 1** plays now."
        assert reply.fields == []

    async def test_a_paused_song_is_jumped_from(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """is_playing() is False while paused; -skip skips a paused song too."""
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=_song(1)))

        vc = await _jump(
            music_bot, mock_ctx, "2", mp=mp, vc=_vc(playing=False, paused=True)
        )

        vc.stop.assert_called_once()  # pyright: ignore[reportAttributeAccessIssue]

    async def test_titles_are_escaped(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Titles are third-party text inside bold: a `**` in one would end it."""
        target = QueueObject(
            webpage_url="https://yt.com/v=x", title="a**b", requester=MagicMock()
        )
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=target))
        mp.current_song = MagicMock(title="c*d")

        await _jump(music_bot, mock_ctx, "1", mp=mp)

        assert "**a**b**" not in (_reply(mock_ctx).description or "")
        assert "**c*d**" not in (_reply(mock_ctx).description or "")

    @pytest.mark.parametrize("position", [None, "", "0", "x", "-1", "2.5"])
    async def test_anything_but_a_position_gets_the_usage(
        self, position: str | None, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(RemoveOutcome(removed=[], positions=[]))

        vc = await _jump(music_bot, mock_ctx, position, mp=mp)

        mp.queue_remove_positions.assert_not_awaited()
        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert "`-jump <position>`" in (_reply(mock_ctx).description or "")

    async def test_nothing_playing_is_refused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(RemoveOutcome(removed=[], positions=[]))

        vc = await _jump(
            music_bot, mock_ctx, "2", mp=mp, vc=_vc(playing=False, paused=False)
        )

        mp.queue_remove_positions.assert_not_awaited()
        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert "Nothing is playing" in (_reply(mock_ctx).description or "")

    async def test_a_song_that_ended_during_the_removal_is_not_stopped(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The removal can wait out the prefetch; a song that ends meanwhile lets
        the loop start the target, and a stop then would skip it."""
        mp = _mp(
            RemoveOutcome(removed=[_song(1)], positions=[1], target=_song(2)),
            live=False,
        )

        vc = await _jump(music_bot, mock_ctx, "2", mp=mp)

        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert _reply(mock_ctx).description == (
            "Skipped 1 queued song — **Song 2** plays next."
        )

    async def test_stops_the_song_playing_before_the_removal(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Read before the removal: what is current after it may be the target."""
        mp = _mp(RemoveOutcome(removed=[], positions=[], target=_song(1)))
        before = mp.current_song

        async def song_changes(*_: object, **__: object) -> RemoveOutcome:
            mp.current_song = MagicMock(title="Song 1")
            return RemoveOutcome(removed=[], positions=[], target=_song(1))

        mp.queue_remove_positions = AsyncMock(side_effect=song_changes)

        await _jump(music_bot, mock_ctx, "1", mp=mp)

        assert mp.stop_if_live.call_args.args[0] is before

    async def test_no_current_song_is_refused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(RemoveOutcome(removed=[], positions=[]))
        mp.current_song = None

        vc = await _jump(music_bot, mock_ctx, "2", mp=mp)

        mp.queue_remove_positions.assert_not_awaited()
        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]

    async def test_no_player_is_refused_and_none_is_built(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Read from mps, never get_mp(), as -skip does: building one would start a
        playback loop as a side effect of a refusal."""
        vc = await _jump(music_bot, mock_ctx, "2", mp=None)

        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert mock_ctx.guild.id not in music_bot.mps
        assert "Nothing is playing" in (_reply(mock_ctx).description or "")

    async def test_a_position_past_the_end_is_refused_before_anything_moves(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Refused before the removal, so a typed `-jump 999999` never asks it to
        clear a million positions."""
        mp = _mp(RemoveOutcome(removed=[], positions=[]), size=2)

        vc = await _jump(music_bot, mock_ctx, "5", mp=mp)

        mp.queue_remove_positions.assert_not_awaited()
        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert "the queue has 2 songs, and #5 is past the end" in (
            _reply(mock_ctx).description or ""
        )

    async def test_a_queue_that_shrank_under_the_removal_skips_nothing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The removal judges the target again under its mutex; past the end there,
        nothing went, so nothing is skipped either."""
        mp = _mp(RemoveOutcome(removed=[], positions=[], missing=(3,), size=1))

        vc = await _jump(music_bot, mock_ctx, "3", mp=mp)

        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        assert "the queue has 1 song, and #3 is past the end" in (
            _reply(mock_ctx).description or ""
        )

    async def test_a_starting_head_is_not_skipped(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Between songs the loop holds #1, and nothing plays to stop: stopping
        anyway would leave #1 to play with the reply claiming the target does."""
        mp = _mp(
            RemoveOutcome(
                removed=[_song(2)], positions=[2], starting=(1,), target=_song(3)
            ),
        )

        vc = await _jump(music_bot, mock_ctx, "3", mp=mp)

        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]
        reply = _reply(mock_ctx)
        assert "#1 is starting now; `-skip` once it plays" in (reply.description or "")
        assert reply.fields[0].value == "#2: Song 2"

    async def test_waits_for_the_restore(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Positions number a queue a restore is still filling until it is done."""
        mp = _mp(RemoveOutcome(removed=[], positions=[]))
        mp.wait_for_restore = AsyncMock(return_value=False)

        vc = await _jump(music_bot, mock_ctx, "2", mp=mp)

        mp.queue_remove_positions.assert_not_awaited()
        vc.stop.assert_not_called()  # pyright: ignore[reportAttributeAccessIssue]

    async def test_records_what_it_did(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = _mp(
            RemoveOutcome(
                removed=[_song(1)],
                positions=[1],
                prefetch_settled=True,
                target=_song(2),
            ),
        )

        with recording_span() as span:
            await _jump(music_bot, mock_ctx, "2", mp=mp)

        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["jump.position"] == 2
        assert recorded["jump.removed"] == 1
        assert recorded["jump.prefetch_settled"] is True
        assert recorded["jump.starting"] is False

    def test_one_jump_at_a_time_per_guild(self) -> None:
        """A double-tapped `-jump 3` would skip the target too."""
        limit = MusicBot.jump._max_concurrency
        assert limit is not None and limit.number == 1
