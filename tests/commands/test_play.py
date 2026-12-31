"""Tests for `-play` (src/commands/play.py)."""

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Coroutine
import json
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
import redis.asyncio as aioredis

from src import config, play_pipeline, wire
from src.guild_state import OFF_SECS, GuildConfig
from src.queue_item import QueueObject
from src.help import CATEGORY_COMMANDS
from src.musicbot import MusicBot
from src.play_placement import ResolveWaitExpired
from src.commands import play as play_cmd
from src.recovery import abandon_cold_start
from src.guild_queue import GuildQueue, RemoveMode, RemoveOutcome
from src.play_placement import (
    PLACE_TIMEOUT_SECS,
    PlaceResult,
    ResolveMode,
    Placement,
    PlayMode,
    PlayRequest,
    _GuildPlays,
    play_key,
    resolve_mode_for,
)
from src.musicplayer import (
    RESTORE_WAIT_SECS,
    _START_WRITE_TIMEOUT,
    InterjectOutcome,
    MusicPlayer,
)
from src.play_pipeline import (
    ResolvedPlaylist,
)
from src.sources import (
    YTSource,
    SourceType,
)
from src.queue_progress import EnqueueProgress
from src.spotify import SpotifyPlaylist
from src.youtube import YTDL, YoutubePlaylist
from tests.helpers import (
    Ask,
    MOCK_QUEUED_ROWS,
    admit,
    command_callback,
    connected_vc,
    in_authors_channel,
    mock_mp,
    no_slow_notice,
    no_typing,
    passthrough_prefetch,
    paused_vc,
    playing_vc,
    queue_object,
    recording_span,
    same_ask,
    seed_queue,
    settle,
    song,
    stalled_config_reads,
    stub_yt_playlist,
)

_ALBUM_LINK = "https://open.spotify.com/album/6WgSCcRfaXuBVfM2TpV0Kl"


def _album_walk(titles: list[str]) -> SpotifyPlaylist:
    return SpotifyPlaylist(
        name="Discovery",
        titles=titles,
        duration_secs=0,
        duration_partial=False,
        unavailable=0,
        artists=["Daft Punk"],
        thumbnail="https://i.scdn.co/cover",
    )


def _sent_descriptions(mock_ctx: MagicMock) -> list[str]:
    """Every embed description the command sent, one message or several."""
    sent: list[str] = []
    for call in mock_ctx.send.call_args_list:
        embeds = [call.kwargs.get("embed"), *(call.kwargs.get("embeds") or [])]
        sent += [e.description or "" for e in embeds if e is not None]
    return sent


# Captured before any test replaces the module attribute: the tests that want the
# REAL insert (the depth is minted there) restore it by name, and the seam every
# other test stubs is `play_pipeline.enqueue_single`.
_REAL_ENQUEUE_SINGLE = play_pipeline.enqueue_single


_ANALYTICS: Ask = {"queued_at": 1752530000.5, "queue_position": 0}


_ORIGIN = "https://yt.com/v=origin"


class TestPlayCommand:
    """Tests for play()'s cold-join parallelism. asyncio.Future stands in for the
    join_task: unlike AsyncMock it is directly awaitable, matching what the real
    Task does when the code says `await join_task`."""

    async def test_cold_join_creates_task_and_awaits_after_queue_source(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join is launched as a task; join_task is awaited after queue_source."""
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        # Resolved Future: done() is True, await returns immediately.
        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task) as mock_create,
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mock_create.assert_called_once()
        play_pipeline.queue_source.assert_awaited_once()
        play_pipeline.enqueue_single.assert_awaited_once()

    async def test_warm_path_skips_join_task(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """When already in voice, no join task is created and queue_source runs directly."""
        mock_ctx.voice_client = playing_vc(mock_ctx)
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task") as mock_create,
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mock_create.assert_not_called()
        play_pipeline.queue_source.assert_awaited_once()

    async def test_cold_join_cancels_inflight_join_when_queue_source_fails(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """queue_source fails while join is still running → join task cancelled, then cleanup()."""
        mock_ctx.voice_client = None
        mock_ctx.guild.voice_client = None

        # Pending Future: done() is False; cancel() marks it cancelled so the
        # subsequent `await join_task` in the guard raises CancelledError (suppressed).
        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        cancel_spy = MagicMock(side_effect=join_task.cancel)
        join_task.cancel = cancel_spy

        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        music_bot.cleanup = AsyncMock()

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        cancel_spy.assert_called_once()
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        mock_ctx.send.assert_awaited()  # error embed shown

    async def test_cold_join_cleans_up_when_join_done_before_queue_source_fails(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join completes first, then queue_source fails → cleanup() called (handles ghost connection)."""
        mock_ctx.voice_client = None
        mock_ctx.guild.voice_client = MagicMock(
            spec=discord.VoiceClient
        )  # join already established voice

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)  # done() is True
        cancel_spy = MagicMock(side_effect=join_task.cancel)
        join_task.cancel = cancel_spy

        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        music_bot.cleanup = AsyncMock()

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        cancel_spy.assert_not_called()  # already done, nothing to cancel
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        mock_ctx.send.assert_awaited()

    async def test_cold_join_cancels_and_cleans_up_partial_connection(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join in-flight but voice partially established → cancel join task, then cleanup()."""
        mock_ctx.voice_client = None
        mock_ctx.guild.voice_client = MagicMock(spec=discord.VoiceClient)

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()  # pending, done() is False
        cancel_spy = MagicMock(side_effect=join_task.cancel)
        join_task.cancel = cancel_spy

        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        music_bot.cleanup = AsyncMock()

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        cancel_spy.assert_called_once()
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        mock_ctx.send.assert_awaited()

    async def test_the_warm_path_hands_queue_source_the_placement_mode(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The mode has no default, but it could still be hardcoded at one call site
        and derived at the other. Both must read it from the placement."""
        mock_ctx.voice_client = playing_vc(mock_ctx)
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task"),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert play_pipeline.queue_source.await_args is not None
        # The literal, not resolve_mode_for(TAIL): comparing production against the
        # same function passes however the call site reads its placement.
        assert (
            play_pipeline.queue_source.await_args.kwargs["mode"] is ResolveMode.FLAT_OK
        )
        assert resolve_mode_for(Placement.TAIL) is ResolveMode.FLAT_OK

    async def test_the_cold_path_hands_queue_source_the_placement_mode(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert play_pipeline.queue_source.await_args is not None
        assert play_pipeline.queue_source.await_args.kwargs["mode"] is ResolveMode.FULL
        assert resolve_mode_for(Placement.COLD_FRONT) is ResolveMode.FULL


class TestPlayAnalytics:
    """The ask-time analytics -play mints and hands to queue_source.

    Asserted on the call rather than on a returned object: queue_source is what
    carries the value into every construction site, and nothing downstream
    restamps it, so the hand-off IS the behavior."""

    async def test_cold_path_is_depth_zero_without_reading_the_queue(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A cold-start song front-inserts ahead of the restored queue and plays
        first, so its depth is 0 by construction — the queue is never asked."""
        mock_ctx.voice_client = None
        mp = mock_mp()
        mp.enqueue_depth = MagicMock(return_value=7)  # would be wrong if read
        music_bot.get_mp = MagicMock(return_value=mp)
        spy = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.queue_source = spy
        play_pipeline.enqueue_single = AsyncMock()

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert spy.await_args is not None
        ask = spy.await_args.kwargs
        assert ask["queued_at"] == mock_ctx.message.created_at.timestamp()
        assert ask["queue_position"] == 0
        mp.enqueue_depth.assert_not_called()

    async def test_warm_path_reads_the_depth_after_the_restore_lands(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Crash recovery reconnects voice BEFORE restore_entries() replays the
        queue. Reading the depth in that window records 0 behind a
        queue about to reappear, so the read waits the restore out."""
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = mock_mp()
        restored = False

        async def _land_the_restore(**_kw: Any) -> bool:
            nonlocal restored
            restored = True
            return True

        mp.wait_for_restore = AsyncMock(side_effect=_land_the_restore)
        # What the real queue answers on either side of the restore.
        mp.enqueue_depth = MagicMock(side_effect=lambda: 12 if restored else 0)
        music_bot.get_mp = MagicMock(return_value=mp)
        spy = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.queue_source = spy

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        queued = mp.queue_put.await_args.args[0]
        assert queued.queue_position == 12

    async def test_warm_path_carries_the_ask_time_and_mints_the_depth_at_the_insert(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = mock_mp()
        mp.enqueue_depth = MagicMock(return_value=7)
        music_bot.get_mp = MagicMock(return_value=mp)
        spy = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.queue_source = spy

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert spy.await_args is not None
        ask = spy.await_args.kwargs
        # The message snowflake, NOT time.time(): gateway delivery lag is real
        # time the user waited, and so is the 1-4s resolve that follows.
        assert ask["queued_at"] == mock_ctx.message.created_at.timestamp()
        # Not read at the ask — two requests resolving together would both read
        # the same depth. The insert reads it.
        assert ask["queue_position"] == 0
        queued = mp.queue_put.await_args.args[0]
        assert queued.queue_position == 7


class TestPlayWhilePaused:
    """-play on a paused song interjects instead of appending
    . Appending would leave the bot silent
        with the request buried behind a paused song."""

    def _paused_mp(self) -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock(title="Paused Song")
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Paused Song",
                resume_position=83,
                was_paused=True,
                returns_paused=False,
            )
        )
        return mp

    async def test_interjects_with_resume_paused_false(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        qobj = QueueObject(
            webpage_url="https://yt.com/v=new",
            title="New Song",
            requester=mock_ctx.author,
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)
        play_pipeline.enqueue_single = AsyncMock()
        mock_ctx.message.add_reaction = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.interject.assert_awaited_once()
        assert mp.interject.await_args.kwargs["resume_paused"] is False
        play_pipeline.enqueue_single.assert_not_awaited()
        mp.queue_put.assert_not_awaited()

    async def test_wording_says_resume_not_return_paused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The song was paused but comes back playing — announcing "will return
        paused" would be wrong. This is why returns_paused exists separately
        from was_paused."""
        mock_ctx.voice_client = paused_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=self._paused_mp())
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=new",
                title="New",
                requester=mock_ctx.author,
            )
        )
        mock_ctx.message.add_reaction = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "Paused Song" in embed.description
        assert "1:23" in embed.description
        assert "will resume from there" in embed.description
        assert "return paused" not in embed.description

    async def test_playing_song_is_not_interjected(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Regression guard: -play on a *playing* bot still appends."""
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=new",
                title="New",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task"),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.interject.assert_not_awaited()
        play_pipeline.enqueue_single.assert_awaited_once()

    async def test_paused_without_current_song_falls_through(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Nothing to interrupt — take the ordinary append path rather than
        building an interjection around a song that isn't there."""
        mock_ctx.voice_client = paused_vc(mock_ctx)
        mp = self._paused_mp()
        mp.current_song = None
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=new",
                title="New",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task"),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.interject.assert_not_awaited()
        play_pipeline.enqueue_single.assert_awaited_once()

    async def test_resume_during_resolution_appends_instead(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A -resume landing during the 1-4s extraction removes the reason to
        interject, so the resolved track is appended rather than interrupting a
        song the user just chose to keep playing."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        mp.enqueue_depth = MagicMock(return_value=9)
        music_bot.get_mp = MagicMock(return_value=mp)
        qobj = QueueObject(
            webpage_url="https://yt.com/v=new", title="New", requester=mock_ctx.author
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)

        async def _resolve_then_resume(*a: Any, **kw: Any) -> Any:
            vc.is_paused.return_value = False  # user hit -resume mid-extraction
            return a[0]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(
                YTDL, "prefetch_stream", new=AsyncMock(side_effect=_resolve_then_resume)
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.interject.assert_not_awaited()
        (queued,) = mp.queue_put.await_args.args
        assert queued.webpage_url == qobj.webpage_url
        assert queued.interjected is False  # must not trigger replace semantics later
        # Re-minted for the append: the 0 minted for an interjection would claim
        # this song played immediately when it waited behind the whole queue.
        assert queued.queue_position == 9

    async def test_resolution_failure_leaves_paused_song_untouched(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Resolution happens before interject, so a failed lookup never stops
        the paused song."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.interject.assert_not_awaited()
        vc.stop.assert_not_called()
        assert mp.current_song is not None
        mock_ctx.send.assert_awaited()  # error embed

    async def test_a_playlist_interjects_its_head_and_keeps_the_tail(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """An interjection takes the whole collection: the head interrupts, the
        rest follow it, and the paused song returns after the last of them."""
        mock_ctx.voice_client = paused_vc(mock_ctx)
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        mock_ctx.message.add_reaction = AsyncMock()
        # Distinct sentinel, not tracks[0]: if the URL ever stops parsing as a
        # playlist, _resolve_interjection_source falls through to queue_source, and
        # the identity assertion below catches it. (Stubbing it at all is also
        # a network guard — an unstubbed one runs a real yt-dlp extraction.)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=fell-through",
                title="X",
                requester=mock_ctx.author,
            )
        )
        url = "https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"
        # parse_input splits the full message to count args — an unset MagicMock
        # content makes every URL fall back to the ytsearch branch.
        mock_ctx.message.content = f"-play {url}"

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

        mp.interject.assert_awaited_once()
        head = mp.interject.await_args.args[0]
        assert (head.webpage_url, head.interjected) == (tracks[0].webpage_url, True)
        # The tail rides along rather than being dropped on the floor.
        assert mp.interject.await_args.kwargs["follow_on"] == tracks[1:]


class TestPlayFrontInsertion:
    """-play on a disconnected bot means "play this", not "play whatever was
    left over": the requested song jumps ahead of the queue persisted by a
    previous -stop, which resumes behind it."""

    async def test_cold_path_enqueues_at_front(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        single_call = play_pipeline.enqueue_single.await_args
        assert single_call is not None
        assert single_call.kwargs["placement"] is Placement.COLD_FRONT

    async def test_cold_path_queues_nothing_when_the_join_never_connected(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join swallows its own failures, so the cold path used to front-insert
        onto a join that never landed — handing loop() a song it can only raise on
        once the gate opens, once per restored entry, with the Redis mirror keeping
        everything it drains."""
        mock_ctx.voice_client = None  # the stub join leaves it that way
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot.cleanup = AsyncMock()

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch(
                "asyncio.create_task", side_effect=lambda c: (c.close(), join_task)[1]
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        play_pipeline.enqueue_single.assert_not_awaited()
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        mp.repark_crashed_head.assert_awaited_once()

    async def test_cold_path_queues_nothing_when_the_restore_never_lands(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """put_front LPUSHes the mirror while restore_entries replays already-listed
        entries in memory only, so inserting against a restore that never read its
        snapshot double-queues the song. Not landing is a reason not to insert."""
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        mp = mock_mp()
        mp.wait_for_restore = AsyncMock(return_value=False)
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot.cleanup = AsyncMock()

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        play_pipeline.enqueue_single.assert_not_awaited()
        music_bot.cleanup.assert_awaited_once_with(mock_ctx.guild)
        assert "wasn't queued" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_cold_path_reparks_the_recovered_head_when_extraction_fails(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The cleanup this path already ran drops the player holding the only copy
        of a crash-recovered song — restore cleared its state fields the moment it
        re-queued it. Order matters: clear_connection() HDELs what the re-park
        writes."""
        mock_ctx.voice_client = None
        calls: list[str] = []
        mp = mock_mp()
        mp.repark_crashed_head = AsyncMock(side_effect=lambda: calls.append("repark"))
        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot.cleanup = AsyncMock(side_effect=lambda _g: calls.append("cleanup"))

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch(
                "asyncio.create_task", side_effect=lambda c: (c.close(), join_task)[1]
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert calls == ["cleanup", "repark"]

    async def test_warm_path_enqueues_at_back(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Regression guard: a -play on a connected bot keeps append semantics."""
        mock_ctx.voice_client = playing_vc()
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task"),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        single_call = play_pipeline.enqueue_single.await_args
        assert single_call is not None
        assert single_call.kwargs["placement"] is Placement.TAIL
        # No playback hold on the warm path — the gate is already open. It DOES
        # wait on the restore, on the same bound as every placement: a put()
        # landing before restore_entries replays leaves the deque holding this
        # song ahead of entries Redis lists behind it.
        mp.defer_playback.assert_not_called()
        assert (
            mp.wait_for_restore.await_args is not None
            and mp.wait_for_restore.await_args.kwargs["timeout"] == RESTORE_WAIT_SECS
        )

    async def test_cold_path_waits_for_restore_before_enqueueing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Ordering: put_front LPUSHes the Redis mirror while
        restore_entries replays already-listed entries in memory only, so
        inserting before restore reads its snapshot double-queues the song."""
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        calls: list[str] = []
        mp = mock_mp()

        async def restored(**_kw: object) -> bool:
            calls.append("restore")
            return True

        mp.wait_for_restore = AsyncMock(side_effect=restored)
        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock(
            side_effect=lambda *a, **kw: calls.append("enqueue")
        )
        music_bot.get_mp = MagicMock(return_value=mp)

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        assert calls == ["restore", "enqueue"]

    async def test_cold_path_holds_playback_gate_across_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join opens the gate as soon as the handshake lands — the hold is what
        stops the restored head from starting while queue_source is still
        extracting."""
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )

        mp = mock_mp()
        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mp)

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        mp.defer_playback.assert_called_once()

    async def test_front_single_uses_queue_put_front_and_sends_resume_notice(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="New Song",
            requester=mock_ctx.author,
        )
        mp = mock_mp(qsize=3)
        mock_ctx.message.add_reaction = AsyncMock()

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.COLD_FRONT,
            cog=music_bot,
        )

        # The put takes the item re-minted with its depth: the same ask, a copy.
        mp.queue_put_front.assert_awaited_once()
        (placed,), _ = mp.queue_put_front.await_args
        assert same_ask(placed, qobj)
        mp.queue_put.assert_not_awaited()
        # The song being started is handed to the builder: it is the only thing
        # in this response that names it (no Now Playing block exists yet).
        mp.build_resume_notice_embed.assert_called_once_with(qobj)
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert embed is mp.build_resume_notice_embed.return_value

    async def test_front_single_sends_nothing_when_nothing_persisted(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """No restored queue means no resumption to announce, and the notice
        exists only to explain a restore — the 👍 plus the Now Playing message
        that follows are the whole response."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="New Song",
            requester=mock_ctx.author,
        )
        mp = mock_mp(qsize=0)
        mock_ctx.message.add_reaction = AsyncMock()

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.COLD_FRONT,
            cog=music_bot,
        )

        mp.queue_put_front.assert_awaited_once()
        (placed,), _ = mp.queue_put_front.await_args
        assert same_ask(placed, qobj)
        mock_ctx.send.assert_not_awaited()

    async def test_front_playlist_inserts_all_tracks_in_order(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Unlike -playnow (first track only), -play front-inserts a playlist in
        full — nothing is playing here to delay the return of."""
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        source = YTSource(
            url="https://yt.com/playlist?list=X", type=SourceType.PLAYLIST
        )
        mp = mock_mp()
        mock_ctx.message.add_reaction = AsyncMock()

        await play_pipeline.enqueue_playlist(
            mock_ctx,
            source,
            ResolvedPlaylist(tracks=tracks),
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.COLD_FRONT,
            **_ANALYTICS,
            origin=_ORIGIN,
            cog=music_bot,
        )

        mp.queue_put_front.assert_awaited_once_with(tracks, prefetch=False)
        mp.queue_put.assert_not_awaited()

    async def test_cold_path_routes_playlist_through_front(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """End-to-end wiring for the playlist half of the cold path: play()'s
        list branch must carry placement=Placement.COLD_FRONT into _enqueue_playlist. Previously
        only _enqueue_playlist was tested directly, leaving this dispatch —
        and the decision that a playlist front-inserts in full — unpinned."""
        mock_ctx.voice_client = None
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]

        play_pipeline.queue_source = AsyncMock(
            return_value=ResolvedPlaylist(tracks=tracks)
        )
        play_pipeline.enqueue_playlist = AsyncMock()
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="test")

        play_pipeline.enqueue_single.assert_not_awaited()
        pl_call = play_pipeline.enqueue_playlist.await_args
        assert pl_call is not None
        assert pl_call.kwargs["placement"] is Placement.COLD_FRONT
        assert pl_call.args[2] == ResolvedPlaylist(tracks=tracks)

    async def test_front_insert_after_restore_orders_both_legs(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        music_player: MusicPlayer,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """End to end against a real GuildQueue and fake Redis: the requested song
        leads, the persisted entries follow in order, both legs agree. Also the
        double-queue regression — put_front LPUSHes onto the same Redis list
        restore_entries replays, so inserting before the snapshot read queues twice."""
        assert music_player.store is not None
        for title in ("Persisted One", "Persisted Two"):
            await fake_redis.rpush(
                music_player.store.queue_key(),
                wire.dumps(
                    {
                        "type": "qobj",
                        "webpage_url": f"https://yt.com/v={title}",
                        "title": title,
                        "requester_id": mock_author.id,
                        "ts": None,
                    }
                ),
            )
        music_player._guild.get_member = MagicMock(return_value=mock_author)
        await music_player._restore_state()
        assert music_player.queue.qsize() == 2

        qobj = QueueObject(
            webpage_url="https://yt.com/v=new", title="New Song", requester=mock_author
        )
        mock_ctx.message.add_reaction = AsyncMock()
        with patch("src.youtube.YTDL.prefetch_stream", new=passthrough_prefetch()):
            await play_pipeline.enqueue_single(
                mock_ctx,
                qobj,
                music_player,
                admit(music_bot, mock_ctx, music_player),
                placement=Placement.COLD_FRONT,
                cog=music_bot,
            )

        titles = [
            queue_object(item).title for item in music_player.queue.display_items()
        ]
        assert titles == ["New Song", "Persisted One", "Persisted Two"]
        assert titles.count("New Song") == 1

        stored = [
            json.loads(raw)["title"]
            for raw in await fake_redis.lrange(music_player.store.queue_key(), 0, -1)
        ]
        assert stored == ["New Song", "Persisted One", "Persisted Two"]

        # The notice counts the RESTORED entries only. Building it after the
        # front insert would say 3 and include the song the Now Playing block
        # is already announcing.
        notice = mock_ctx.send.await_args.kwargs["embed"]
        queued = next(f for f in notice.fields if f.name == "Queued")
        assert queued.value == "**2** songs"


class TestCommandArgumentBinding:
    """`-play`, `-playnow` and `-remove` all consume the rest of the line, because
    a positional binds ONE WORD: `-play` stores its argument as the origin
    `-remove` matches on, so `-play never gonna give you up` would record
    `"never"` and `-remove never` would become a wildcard over every song starting
    with it. Asserted on the callback signature, since that is where the binding
    lives."""

    @pytest.mark.parametrize("name", ["play", "remove"])
    def test_the_argument_consumes_the_rest_of_the_line(self, name: str) -> None:
        import inspect

        callback = getattr(MusicBot, name).callback
        param = list(inspect.signature(callback).parameters.values())[2]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, (
            f"-{name}'s {param.name} is positional; discord.py will bind one word"
        )

    @pytest.mark.parametrize(
        "typed,expected",
        [
            ("never gonna give you up", "never gonna give you up"),
            ("some song   ", "some song"),  # read_rest keeps trailing whitespace
        ],
    )
    async def test_what_the_user_typed_reaches_queue_source_whole(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        typed: str,
        expected: str,
    ) -> None:
        """The end-to-end C1 guards: the origin -remove matches on is the whole
        line, stripped. Previously it was the first word."""
        mock_ctx.message.content = f"-play {typed}"
        mock_ctx.voice_client = connected_vc()
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=typed)

        call = play_pipeline.queue_source.await_args
        assert call is not None
        assert call.kwargs["origin"] == expected


class TestNowFlagRouting:
    """The six rows of the branch matrix, over one command body — what stops a later
    edit quietly swapping a leg. Every row also asserts _command_error was not
    awaited: the body wraps everything, so a row could otherwise pass on a
    TypeError from an under-configured mock."""

    @staticmethod
    def _vc(
        *, playing: bool = False, paused: bool = False, ctx: Optional[MagicMock] = None
    ) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = playing
        vc.is_paused.return_value = paused
        vc.is_connected.return_value = True
        return in_authors_channel(vc, ctx)

    def _wire(
        self, music_bot: MusicBot, mock_ctx: MagicMock, *, live: bool
    ) -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock() if live else None
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        play_pipeline.interject_flow = AsyncMock()
        play_cmd.abandon_cold_start = AsyncMock()
        music_bot._command_error = AsyncMock()
        mock_ctx.invoke = AsyncMock()
        seams = MagicMock()
        seams.mp = mp
        seams.queue_source = play_pipeline.queue_source
        seams.enqueue_single = play_pipeline.enqueue_single
        seams.interject = play_pipeline.interject_flow
        seams.command_error = music_bot._command_error
        seams.abandon = play_cmd.abandon_cold_start
        return seams

    @pytest.mark.parametrize(
        "flag,connected,playing,paused,interjects,resume_paused,enqueued_as",
        [
            # flag      connected playing paused  interjects  resume_paused  placement
            #
            # `enqueued_as` is None where no enqueue is expected: an interjection
            # never reaches _enqueue_single, and a disconnected row abandons at
            # _join_succeeded because the mocked join leaves no voice client.
            ("", False, False, False, False, None, None),
            ("", True, True, False, False, None, Placement.TAIL),
            ("", True, False, True, True, False, None),
            ("", True, False, False, False, None, Placement.TAIL),
            ("--now ", False, False, False, False, None, None),
            ("--now ", True, True, False, True, True, None),
            ("--now ", True, False, True, True, True, None),
            # Connected with nothing live: no song to interrupt, so `--now` cannot
            # interject, but it still jumps the queue. That state lasts every
            # song-resolve and the whole of a restored queue's first song.
            ("--now ", True, False, False, False, None, Placement.NEXT),
            # `--next` never interjects. The paused row is the carve-out: plain `-play`
            # interjects there so the request is not buried behind a paused song, and
            # with `--next` it IS next already.
            ("--next ", False, False, False, False, None, None),
            ("--next ", True, True, False, False, None, Placement.NEXT),
            ("--next ", True, False, True, False, None, Placement.NEXT),
            ("--next ", True, False, False, False, None, Placement.NEXT),
        ],
    )
    async def test_the_branch_matrix(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        flag: str,
        connected: bool,
        playing: bool,
        paused: bool,
        interjects: bool,
        resume_paused: Optional[bool],
        enqueued_as: Optional[Placement],
    ) -> None:
        live = connected and (playing or paused)
        seams = self._wire(music_bot, mock_ctx, live=live)
        mock_ctx.voice_client = (
            self._vc(playing=playing, paused=paused) if connected else None
        )

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"{flag}never gonna give you up"
            )

        seams.command_error.assert_not_awaited()
        if interjects:
            seams.interject.assert_awaited_once()
            assert (
                seams.interject.await_args.kwargs.get("resume_paused", True)
                is resume_paused
            )
        else:
            seams.interject.assert_not_awaited()
            seams.queue_source.assert_awaited_once()
        if enqueued_as is None:
            seams.enqueue_single.assert_not_awaited()
        else:
            assert seams.enqueue_single.await_args.kwargs["placement"] is enqueued_as

    async def test_next_does_not_tear_the_player_down_when_the_restore_fails(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The trap in sharing the cold path's restore guard: every front insert
        waits out an in-flight restore (put_front LPUSHes the list restore_entries
        replays), but the cold path answers a failed wait with _abandon_cold_start,
        which on a warm player would stop the music over a Redis blink."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        seams.mp.wait_for_restore = AsyncMock(return_value=False)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--next song"
            )

        seams.abandon.assert_not_awaited()
        seams.enqueue_single.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "saved queue" in mock_ctx.send.call_args.kwargs["embed"].description

    async def test_next_records_the_depth_it_actually_waits_behind(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """It goes to the front, so it waits behind the playing song and nothing
        else — never the queue depth enqueue_depth() would report. That number is
        written to Postgres once and never revisited."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        seams.mp.enqueue_depth = MagicMock(return_value=17)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)
        # The real insert: the depth is minted there, not at the ask.
        play_pipeline.enqueue_single = _REAL_ENQUEUE_SINGLE

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--next song"
            )

        queued = seams.mp.queue_put_next.await_args.args[0]
        assert queued.queue_position == 1
        seams.mp.enqueue_depth.assert_not_called()

    @pytest.mark.parametrize("flag", ["", "--now "])
    async def test_a_connected_but_idle_player_does_not_interject(
        self, music_bot: MusicBot, mock_ctx: MagicMock, flag: str
    ) -> None:
        """A live current_song is necessary but not sufficient: it outlives the song
        (the loop clears it after the end), so a client neither playing nor paused
        has nothing to interrupt, and `--now` would replay a finished song's final
        seconds. The matrix rows all pair a live song with a live client."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=False, paused=False)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"{flag}song"
            )

        seams.interject.assert_not_awaited()
        seams.queue_source.assert_awaited_once()
        seams.command_error.assert_not_awaited()

    async def test_a_paused_song_returns_playing_without_the_flag(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The ONE semantic difference between the two legs, and the only thing
        the merge could silently lose. `-play` on a paused song brings it back
        PLAYING — "-play means play" — where `--now` restores it paused."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(paused=True, ctx=mock_ctx)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="song")

        kwargs = seams.interject.await_args.kwargs
        assert kwargs["resume_paused"] is False
        # require_paused is the second difference: a -resume landing during the
        # 1-4s resolve removes the reason to interject, so that leg appends
        # instead. The --now leg has no such reason to lose.
        assert kwargs["require_paused"] is True

    async def test_the_flag_leg_does_not_require_paused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now song")

        kwargs = seams.interject.await_args.kwargs
        assert kwargs.get("require_paused", False) is False

    @pytest.mark.parametrize("live", [True, False])
    async def test_the_origin_never_carries_the_flag(
        self, music_bot: MusicBot, mock_ctx: MagicMock, live: bool
    ) -> None:
        """-remove matches on the query without the flag, on BOTH the interject row
        and the ordinary row (the ordinary path passes origin=url at three call
        sites). A leak fails silently: the enqueue and the reply look normal, and
        only `-remove never gonna give you up` later finds nothing."""
        seams = self._wire(music_bot, mock_ctx, live=live)
        mock_ctx.voice_client = (
            self._vc(playing=True, ctx=mock_ctx) if live else connected_vc()
        )
        typed = "never gonna give you up"

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {typed}"
            )

        seams.command_error.assert_not_awaited()
        if live:
            # _interject_flow resolves its own source; it receives the query.
            assert seams.interject.await_args.args[1] == typed
        else:
            assert seams.queue_source.await_args.kwargs["origin"] == typed

    async def test_the_flag_leaves_a_link_parseable_as_a_link(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-p --now <link>` must reach parse_url: with the flag stripped the link
        is one token, so it parses as a URL and not as a two-word search."""
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = connected_vc(mock_ctx)
        url = "https://youtu.be/dQw4w9WgXcQ"

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {url}"
            )

        source = seams.queue_source.await_args.args[1]
        assert isinstance(source, YTSource)
        assert source.url == url
        assert source.ytsearch is None

    async def test_a_dash_typo_asks_instead_of_searching(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = connected_vc(mock_ctx)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="-now song")

        seams.queue_source.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "--now" in mock_ctx.send.call_args.kwargs["embed"].description

    async def test_the_flag_with_nothing_behind_it_asks(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = connected_vc(mock_ctx)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now")

        seams.queue_source.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "url" in mock_ctx.send.call_args.kwargs["embed"].description

    @pytest.mark.parametrize(
        "live,title",
        [(True, "Failed to play song now"), (False, "Failed to queue song")],
    )
    async def test_the_error_title_names_the_branch_not_the_flag(
        self, music_bot: MusicBot, mock_ctx: MagicMock, live: bool, title: str
    ) -> None:
        """`-p --now x` on an idle bot queues like any other -play, so "failed to
        play song now" would describe an interjection that never happened."""
        seams = self._wire(music_bot, mock_ctx, live=live)
        mock_ctx.voice_client = (
            self._vc(playing=True, ctx=mock_ctx) if live else connected_vc()
        )
        boom = RuntimeError("nope")
        seams.interject.side_effect = boom
        seams.queue_source.side_effect = boom

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now song")

        assert seams.command_error.await_args.kwargs["title"] == title


# ── -play argument parsing ────────────────────────────────────────────────────


class TestNowFlag:
    """`-p --now` end to end: resolve one song, interrupt, and report."""

    @pytest.fixture
    def live_mp(self) -> MagicMock:
        """A MusicPlayer mock with a song playing, built on mock_mp(): the not-live
        rows run play()'s real cold-start machinery, which needs defer_playback as
        an async CM and an awaitable wait_for_restore."""
        from src.musicplayer import InterjectOutcome

        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=False,
            )
        )
        return mp

    @pytest.fixture
    def live_vc(self, mock_ctx: MagicMock) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        return in_authors_channel(vc, mock_ctx)

    async def test_idle_runs_the_ordinary_path(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Nothing live to interrupt, so this queues like any other -play — through
        the same body, so the checks, the hooks and the bucket all apply."""
        mp = mock_mp()
        mp.current_song = None
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.voice_client = connected_vc(mock_ctx)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        play_pipeline.interject_flow = AsyncMock()
        music_bot._command_error = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        play_pipeline.interject_flow.assert_not_awaited()
        play_pipeline.enqueue_single.assert_awaited_once()
        # Without this the test passes on a TypeError from an under-configured
        # mock: the body swallows everything into _command_error.
        music_bot._command_error.assert_not_awaited()

    async def test_no_voice_client_runs_the_ordinary_path(
        self, music_bot: MusicBot, mock_ctx: MagicMock, live_mp: MagicMock
    ) -> None:
        """A live current_song is not enough — with no voice client there is
        nothing to interrupt, so this takes the cold-start path instead."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = None
        mock_ctx.invoke = AsyncMock()
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.interject_flow = AsyncMock()
        play_cmd.abandon_cold_start = AsyncMock()
        music_bot._command_error = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        play_pipeline.interject_flow.assert_not_awaited()
        play_pipeline.queue_source.assert_awaited_once()
        music_bot._command_error.assert_not_awaited()

    async def test_live_song_interjects(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        qobj = QueueObject(
            webpage_url="https://yt.com/v=x", title="Urgent", requester=mock_ctx.author
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        # The origin reaches the song through yt_source's required user_input, not
        # a post-hoc assignment — so with queue_source mocked out, assert it was
        # PASSED. A real yt_source stamps it (see test_youtube).
        origin_call = play_pipeline.queue_source.await_args
        assert origin_call is not None
        assert origin_call.kwargs["origin"] == "test"
        live_mp.interject.assert_awaited_once()
        head, vc_arg = live_mp.interject.await_args.args
        # The head interject() is handed carries the marker; the resolve's own
        # object is left as it came.
        assert head.webpage_url == qobj.webpage_url
        assert head.interjected is True
        assert vc_arg is live_vc
        assert live_mp.interject.await_args.kwargs == {
            "resume_paused": True,
            "follow_on": [],
        }
        # Confirmation embed names both songs and the resume position.
        embed = mock_ctx.send.call_args.kwargs["embed"]
        # interject_resolved's `lead` default: -replay overrides it, --now does not.
        assert embed.title == "▶️ Playing now: Urgent"
        assert "Original Song" in embed.description
        assert "2:31" in embed.description
        mock_ctx.message.add_reaction.assert_awaited_once_with("⏯️")

    async def test_paused_wording(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """`--now` restores exactly what it interrupted, so a paused song is
        announced as returning paused. returns_paused is what the wording keys
        off — was_paused alone is the observed state and is also True on the
        -play path, where the song comes back playing."""
        from src.musicplayer import InterjectOutcome

        live_mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=True,
                returns_paused=True,
            )
        )
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "return paused" in embed.description

    async def test_near_end_wording(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The one outcome-wording branch with no coverage. Worth pinning now:
        re-keys these branches off
        returns_paused, and an unpinned branch could silently change text."""
        from src.musicplayer import InterjectOutcome

        live_mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Almost Done",
                resume_position=None,
                was_paused=False,
            )
        )
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "Almost Done" in embed.description
        assert "nearly finished" in embed.description
        assert "will not resume" in embed.description

    async def test_a_pending_restart_is_what_the_reply_promises(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """No resume position here either, but "will not resume" would be false:
        the song's restart plays after the interjection."""
        from src.musicplayer import InterjectOutcome

        live_mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Again",
                resume_position=None,
                was_paused=False,
                restart_pending=True,
            )
        )
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "plays again from `0:00` after this" in embed.description
        assert "will not resume" not in embed.description

    async def test_interjecting_over_an_interjection_promises_a_return(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """Interjections stack, so a song that was itself interjected gets
        the ordinary resume wording. This used to be its own branch announcing
        "it will not return" — the reply must never say that of a parked song."""
        from src.musicplayer import InterjectOutcome

        live_mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Old Interjection",
                resume_position=151,
                was_paused=False,
            )
        )
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "Old Interjection" in embed.description
        assert "will resume at" in embed.description
        assert "will not return" not in embed.description

    async def test_interject_none_front_enqueues_with_confirmation(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """Song ended mid-resolve: the resolved qobj is front-inserted directly, not
        by re-invoking -play, which would re-parse, re-resolve and (for playlists)
        enqueue every track right after the first-track-only notice. The user still
        gets a confirmation embed."""
        live_mp.interject = AsyncMock(return_value=None)
        live_mp.queue_put_next = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        mock_ctx.invoke = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://yt.com/v=x", title="Urgent", requester=mock_ctx.author
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        # Resolved once: a second resolve would re-parse and, for a playlist,
        # enqueue every track again.
        play_pipeline.queue_source.assert_awaited_once()
        # queue_put_next, not queue_put_front: the embed promises "play next", and
        # the loop's prefetch holds a claim a bare front-insert lands behind.
        # prefetch=False — the stream was warmed, so it must not warm again.
        live_mp.queue_put_next.assert_awaited_once()
        (queued,) = live_mp.queue_put_next.await_args.args[0]
        assert live_mp.queue_put_next.await_args.kwargs == {"prefetch": False}
        assert queued.webpage_url == qobj.webpage_url
        # interject() also returns None when the loop moved on to a DIFFERENT
        # song, which this insert waits behind: one, not the 0 an interjection
        # would have had, and not the queue depth — it goes to the front.
        assert queued.queue_position == 1
        # The interjection marker must not leak onto a normally queued song —
        # a later interjection would otherwise "replace" it without a resume entry.
        assert queued.interjected is False
        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "Playing next" in embed.title
        assert "already ended" in embed.description
        mock_ctx.message.add_reaction.assert_awaited_once_with("⏯️")

    async def test_only_the_head_of_a_playlist_is_marked_interjected(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """`interjected` means "this song cut the line": true of the head, not of the
        tracks behind it. It is attribution only (a span attribute), so marking them
        all would quietly file every track of a 500-song `--now` as an interjection."""
        # Captured at the call: the marker rides the head interject() is handed.
        marks: list[list[bool]] = []

        async def _record(qobj: QueueObject, _vc: Any, **kw: Any) -> None:
            marks.append([qobj.interjected, *(i.interjected for i in kw["follow_on"])])
            return None

        live_mp.interject = AsyncMock(side_effect=_record)
        live_mp.queue_put_next = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        mock_ctx.message.add_reaction = AsyncMock()
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await command_callback(MusicBot.play)(
                music_bot,
                mock_ctx,
                url="--now https://www.youtube.com/playlist?list=PLabc",
            )

        assert marks == [[True, False, False]]

    async def test_a_playlist_that_fell_through_says_how_many_it_queued(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """Same fall-through, with a playlist behind it: all N front-insert while
        the reply named Track 1 alone. Nothing was interrupted here, so the head is
        QUEUED — it counts, and -remove reaches it."""
        live_mp.interject = AsyncMock(return_value=None)
        live_mp.queue_put_next = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        mock_ctx.message.add_reaction = AsyncMock()
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        url = "https://www.youtube.com/playlist?list=PLabc"

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {url}"
            )

        live_mp.queue_put_next.assert_awaited_once()
        queued = live_mp.queue_put_next.await_args.args[0]
        assert [t.webpage_url for t in queued] == [t.webpage_url for t in tracks]
        assert live_mp.queue_put_next.await_args.kwargs == {"prefetch": False}
        description = mock_ctx.send.call_args.kwargs["embed"].description
        assert "**3** songs" in description
        assert "-remove" in description
        # No -skip caveat: nothing is playing that -remove cannot reach.
        assert "`-skip`" not in description

    async def test_spotify_playlist_interjects_head_and_queues_the_rest(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.playlist = AsyncMock(
            return_value=SpotifyPlaylist(
                name=None,
                titles=["First Song", "Second"],
                duration_secs=0,
                duration_partial=False,
                unavailable=0,
            )
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=first",
            title="First Song",
            requester=mock_ctx.author,
        )

        with patch(
            "src.play_pipeline.YTDL.yt_source", new=AsyncMock(return_value=qobj)
        ) as ys:
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {url}"
            )

        music_bot.spotify.playlist.assert_awaited_once()
        assert music_bot.spotify.playlist.call_args.args == ("37i9dQZF1DXcBWIGoYBM5M",)
        ys.assert_awaited_once()
        assert ys.call_args.args[1] == "ytsearch:First Song"
        live_mp.interject.assert_awaited_once()
        head = live_mp.interject.call_args.args[0]
        assert (head.webpage_url, head.interjected) == (qobj.webpage_url, True)
        # Only the HEAD is resolved to a playable song: the rest stay lazy YouTube
        # searches, which is what keeps a 100-track album from paying 100 searches
        # before a note is heard.
        follow_on = live_mp.interject.call_args.kwargs["follow_on"]
        assert [item.search for item in follow_on] == ["ytsearch:Second"]
        notices = [
            c.kwargs["embed"].description
            for c in mock_ctx.send.call_args_list
            if "embed" in c.kwargs
        ]
        # ONE: the tail. The head is playing, so -remove cannot take it back out.
        assert any("**1** song" in d for d in notices), notices
        assert any("`-skip`" in d for d in notices), notices

    async def test_yt_playlist_interjects_first_track_only(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        url = "https://www.youtube.com/playlist?list=PLtest123"
        first = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Track One",
            requester=mock_ctx.author,
        )
        second = QueueObject(
            webpage_url="https://yt.com/v=2",
            title="Track Two",
            requester=mock_ctx.author,
        )

        with patch(
            "src.play_pipeline.YTDL.yt_playlist",
            new=stub_yt_playlist([first, second]),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {url}"
            )

        live_mp.interject.assert_awaited_once()
        head = live_mp.interject.call_args.args[0]
        assert (head.webpage_url, head.interjected) == (first.webpage_url, True)

    async def test_error_shows_command_error(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(side_effect=Exception("yt-dlp failed"))

        await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        live_mp.interject.assert_not_awaited()
        mock_ctx.send.assert_awaited()  # error embed

    async def test_interject_receives_the_head_the_warm_handed_back(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """prefetch_stream hands the head back with its embed fields back-filled;
        interject() must get that copy, or the card shows the bare ask."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        qobj = QueueObject(
            webpage_url="https://yt.com/v=x", title="Urgent", requester=mock_ctx.author
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)
        prefetch = AsyncMock(
            side_effect=lambda qo, *, redis=None, confirm=False: dataclasses.replace(
                qo, duration=180, uploader="Chan"
            )
        )

        with patch("src.play_pipeline.YTDL.prefetch_stream", new=prefetch):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        assert live_mp.interject.await_args is not None
        head = live_mp.interject.await_args.args[0]
        assert (head.duration, head.uploader, head.interjected) == (180, "Chan", True)

    async def test_warms_stream_cache_before_interjecting(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The stream-URL cache is warmed before interject stops the current
        song — a cache miss at dequeue would otherwise put yt-dlp dead air
        between the interrupt and the interjected song starting."""
        from src.musicplayer import InterjectOutcome

        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        qobj = QueueObject(
            webpage_url="https://yt.com/v=x", title="Urgent", requester=mock_ctx.author
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)

        order: list[str] = []
        prefetch = AsyncMock(
            side_effect=lambda *a, **k: order.append("prefetch") or a[0]
        )
        outcome = InterjectOutcome(
            interrupted_title="Original Song",
            resume_position=151,
            was_paused=False,
        )

        def _interject_effect(*args: Any, **kwargs: Any) -> InterjectOutcome:
            order.append("interject")
            return outcome

        live_mp.interject = AsyncMock(side_effect=_interject_effect)

        with patch("src.play_pipeline.YTDL.prefetch_stream", new=prefetch):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        assert prefetch.await_args is not None
        (warmed,) = prefetch.await_args.args
        assert (warmed.webpage_url, warmed.interjected) == (qobj.webpage_url, True)
        # confirm=True: a stale cached verdict is probed here, not after the stop.
        assert prefetch.await_args.kwargs == {"redis": music_bot.redis, "confirm": True}
        assert order == ["prefetch", "interject"]

    async def test_the_prefetch_settles_before_the_place_lock(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """interject()'s own neutralize cancels a prefetch that can be pinned in
        the yt-dlp executor. Run inside _place that wait IS the guild's lock, held
        while every sibling -play in the guild burns its own bound against it and
        reports a Redis outage that never happened."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        order: list[str] = []
        live_mp.settle_prefetch = AsyncMock(
            side_effect=lambda *a, **k: order.append("settle")
        )
        real_place = music_bot._plays.place

        @contextlib.asynccontextmanager
        async def _spy(req: PlayRequest) -> AsyncIterator[PlaceResult]:
            order.append("place")
            async with real_place(req) as verdict:
                yield verdict

        music_bot._plays.place = _spy
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        assert order == ["settle", "place"]

    async def test_two_concurrent_now_flags_interject_one_at_a_time(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """Two `--now` resolving together, driven through the command. Overlapping,
        each would park a resume tail for a song the other already stopped, and one
        play's history row goes with it; only an end-to-end drive proves the
        command takes the lock."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        music_bot._command_error = AsyncMock()
        gate = asyncio.Event()

        async def _resolve(_ctx: Any, _source: Any, **kw: Any) -> QueueObject:
            await gate.wait()
            return QueueObject(
                webpage_url=f"https://yt.com/v={kw['origin']}",
                title=kw["origin"],
                requester=mock_ctx.author,
            )

        play_pipeline.queue_source = AsyncMock(side_effect=_resolve)

        inside = 0
        overlapped = False

        async def _interject(*_a: Any, **_k: Any) -> InterjectOutcome:
            nonlocal inside, overlapped
            inside += 1
            overlapped = overlapped or inside > 1
            await asyncio.sleep(0)  # a suspension point inside the hold
            inside -= 1
            return InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=False,
            )

        live_mp.interject = AsyncMock(side_effect=_interject)

        with no_typing("src.commands.play.background_typing"):
            tasks = [
                asyncio.create_task(
                    command_callback(MusicBot.play)(
                        music_bot, mock_ctx, url=f"--now s{n}"
                    )
                )
                for n in (1, 2)
            ]
            await settle()
            assert play_pipeline.queue_source.await_count == 2  # both resolving at once
            gate.set()
            await asyncio.gather(*tasks)

        assert live_mp.interject.await_count == 2  # neither was dropped
        assert not overlapped
        music_bot._command_error.assert_not_awaited()

    async def test_next_settles_the_prefetch_before_the_place_lock(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """--next reaches the same cancel by another road: queue_put_next
        neutralizes the prefetch, and a prefetch pinned in the yt-dlp executor
        cannot be interrupted. Run under the lock it holds the guild's place
        section for the whole extraction, and a --next that outlives the bound is
        cancelled mid-neutralize — not queued, while the notice says it may be."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Next up",
                requester=mock_ctx.author,
            )
        )

        order: list[str] = []
        live_mp.settle_prefetch = AsyncMock(
            side_effect=lambda *a, **k: order.append("settle")
        )
        real_place = music_bot._plays.place

        @contextlib.asynccontextmanager
        async def _spy(req: PlayRequest) -> AsyncIterator[PlaceResult]:
            order.append("place")
            async with real_place(req) as verdict:
                yield verdict

        music_bot._plays.place = _spy
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--next test"
            )

        assert order == ["settle", "place"]
        live_mp.interject.assert_not_awaited()  # --next never interrupts

    # ── An album takes every interjection branch a playlist does ──────────────

    async def test_now_with_an_album_interrupts_and_calls_it_an_album(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.album = AsyncMock(return_value=_album_walk(["Head", "Two"]))
        music_bot.spotify.playlist = AsyncMock()
        head = QueueObject(
            webpage_url="https://yt.com/v=h", title="Head", requester=mock_ctx.author
        )
        with patch(
            "src.play_pipeline.YTDL.yt_source", new=AsyncMock(return_value=head)
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {_ALBUM_LINK}"
            )

        music_bot.spotify.album.assert_awaited_once()
        music_bot.spotify.playlist.assert_not_awaited()
        live_mp.interject.assert_awaited_once()
        sent = _sent_descriptions(mock_ctx)
        assert any("from the album" in d for d in sent), sent
        assert not any("from the playlist" in d for d in sent), sent

    async def test_now_with_an_album_over_a_song_that_already_ended(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        live_mp.interject = AsyncMock(return_value=None)
        live_mp.queue_put_next = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        mock_ctx.message.add_reaction = AsyncMock()
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.album = AsyncMock(return_value=_album_walk(["Head", "Two"]))
        head = QueueObject(
            webpage_url="https://yt.com/v=h", title="Head", requester=mock_ctx.author
        )
        with patch(
            "src.play_pipeline.YTDL.yt_source", new=AsyncMock(return_value=head)
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {_ALBUM_LINK}"
            )

        sent = _sent_descriptions(mock_ctx)
        assert any(
            "already ended" in d and "whole album back out" in d for d in sent
        ), sent

    async def test_an_album_over_a_paused_song_resumed_mid_walk_is_appended(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        live_vc.is_playing.return_value = False
        live_vc.is_paused.return_value = True
        mock_ctx.voice_client = live_vc
        assert music_bot.spotify is not None  # fixture provides a mock client

        async def _album(_aid: str, *, on_progress: Any = None) -> SpotifyPlaylist:
            live_vc.is_paused.return_value = False  # a -resume lands mid-walk
            live_vc.is_playing.return_value = True
            return _album_walk(["Head", "Two", "Three"])

        music_bot.spotify.album = AsyncMock(side_effect=_album)
        head = QueueObject(
            webpage_url="https://yt.com/v=h", title="Head", requester=mock_ctx.author
        )
        with patch(
            "src.play_pipeline.YTDL.yt_source", new=AsyncMock(return_value=head)
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=_ALBUM_LINK)

        live_mp.interject.assert_not_awaited()
        note = live_mp.build_queued_song_embed.call_args.kwargs["note"]
        assert "**3** songs from the album" in note, note
        assert "whole album back out" in note, note


class TestPlacementInsertsAndConfirmations:
    """Where each placement puts its songs, and what its confirmation says."""

    @staticmethod
    def _playing_mp(head: Any = None) -> MagicMock:
        """A player with a song live and `head` at the queue front. The default
        head is a fresh Mock, i.e. NOT the song being queued."""
        mp = MagicMock()
        mp.queue.qsize.return_value = 0
        mp.queue.peek_next = MagicMock(
            return_value=head if head is not None else MagicMock()
        )
        mp.queue_put = AsyncMock()
        if head is not None:
            # The depth stamp re-mints the item, so the head the put lands is what
            # the put was given, not the caller's object.
            async def _land(item: QueueObject, **_: Any) -> None:
                mp.queue.peek_next = MagicMock(return_value=item)

            mp.queue_put = AsyncMock(side_effect=_land)
        mp.repin_now_playing = AsyncMock(return_value=True)
        return mp

    @staticmethod
    def _paused_mp() -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock(title="Paused Song")
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Paused Song",
                resume_position=83,
                was_paused=True,
                returns_paused=False,
            )
        )
        return mp

    @pytest.mark.parametrize(
        ("argument", "warned"),
        [
            ("https://youtu.be/dQw4w9WgXcQ?t=banana", True),
            ("-ts 1:32 https://youtu.be/dQw4w9WgXcQ?t=banana", False),
        ],
    )
    async def test_a_resume_mid_resolve_carries_the_timestamp_warning_to_the_append(
        self, music_bot: MusicBot, mock_ctx: MagicMock, argument: str, warned: bool
    ) -> None:
        """interject_flow computes the warning and interject_resolved hands it to
        the append a -resume turns the request into: the dead `t=` changed where the
        song starts, unless `--timestamp` set the offset instead."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=dQw4w9WgXcQ",
                title="Song",
                requester=mock_ctx.author,
                duration=212,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()

        async def _resolve_then_resume(*a: Any, **kw: Any) -> Any:
            vc.is_paused.return_value = False
            return a[0]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(
                YTDL, "prefetch_stream", new=AsyncMock(side_effect=_resolve_then_resume)
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=argument)

        mp.interject.assert_not_awaited()
        call = play_pipeline.enqueue_single.await_args
        assert call is not None
        warning = call.kwargs["warning"]
        if warned:
            assert warning is not None and "banana" in warning
        else:
            assert warning is None

    async def test_a_resume_mid_resolve_still_queues_the_rest_of_the_playlist(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The append path has a playlist behind it too. A `-resume` during the
        extraction turns the interjection into an append, and the head arrived with
        the rest of its playlist; the tracks follow the head to the tail, and losing
        them would be silent — no error, and a reply saying the song was queued."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        play_pipeline.enqueue_single = AsyncMock()
        mock_ctx.message.add_reaction = AsyncMock()
        url = "https://www.youtube.com/playlist?list=PLabc"

        async def _resolve_then_resume(*a: Any, **kw: Any) -> Any:
            vc.is_paused.return_value = False  # user hit -resume mid-extraction
            return a[0]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
            patch.object(
                YTDL, "prefetch_stream", new=AsyncMock(side_effect=_resolve_then_resume)
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

        mp.interject.assert_not_awaited()
        single_call = play_pipeline.enqueue_single.await_args
        assert single_call is not None
        # The head reaches the append with the interjection marker taken off.
        assert (single_call.args[1].webpage_url, single_call.args[1].interjected) == (
            tracks[0].webpage_url,
            False,
        )
        # Behind the head, through the same insert, so the two land in order.
        assert list(single_call.kwargs["follow_on"]) == tracks[1:]
        # And SAID so. Queueing a playlist behind a reply that names one song is
        # how 199 tracks arrive unannounced.
        note = single_call.kwargs["note"]
        assert "**3** songs" in note
        assert "-remove" in note

    async def test_a_resume_mid_resolve_is_droppable_until_the_append_places(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The interjection's hold ends without inserting anything, and the append
        takes the lock again. A -remove landing between the two must still find the
        request and drop it: marked placed, it saw nothing queued and nothing in
        flight, and the playlist landed after the reply said it had not."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.message.add_reaction = AsyncMock()
        url = "https://www.youtube.com/playlist?list=PLabc"
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        append = play_pipeline.enqueue_single
        stopped: list[Any] = []

        async def _remove_lands_first(*args: Any, **kwargs: Any) -> None:
            stopped.extend(music_bot._plays.inflight(play_key(mock_ctx), "remove"))
            await append(*args, **kwargs)

        async def _resolve_then_resume(*a: Any, **kw: Any) -> Any:
            vc.is_paused.return_value = False
            return a[0]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(
                YTDL,
                "yt_playlist",
                new=AsyncMock(
                    return_value=YoutubePlaylist(
                        title=None, tracks=tracks, unavailable=0
                    )
                ),
            ),
            patch.object(
                YTDL, "prefetch_stream", new=AsyncMock(side_effect=_resolve_then_resume)
            ),
            patch.object(play_pipeline, "enqueue_single", new=_remove_lands_first),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

        assert len(stopped) == 1
        mp.queue_put.assert_not_awaited()

    async def test_a_resume_mid_resolve_restamps_the_tail_it_moved(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The tail's ask-time depths were minted for a FRONT insert (1..N-1), and
        this path sends it to the back instead. play_history keeps whatever number
        is on them forever, so the head being re-minted and the tail not left one
        row at the real depth and the rest claiming the front of the queue."""
        vc = paused_vc(mock_ctx)
        mock_ctx.voice_client = vc
        mp = self._paused_mp()
        mp.enqueue_depth = MagicMock(return_value=20)
        music_bot.get_mp = MagicMock(return_value=mp)
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
                queued_at=1.0,
                queue_position=i,
            )
            for i in range(3)
        ]
        mock_ctx.message.add_reaction = AsyncMock()

        async def _resolve_then_resume(*a: Any, **kw: Any) -> Any:
            vc.is_paused.return_value = False
            return a[0]

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
            patch.object(
                YTDL, "prefetch_stream", new=AsyncMock(side_effect=_resolve_then_resume)
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="https://www.youtube.com/playlist?list=PLabc"
            )

        (call,) = mp.queue_put.await_args_list
        assert [item.webpage_url for item in call.args[0]] == [
            t.webpage_url for t in tracks
        ]
        assert [item.queue_position for item in call.args[0]] == [20, 21, 22]

    async def test_playlist_interjects_head_first_and_queues_the_rest(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The head interrupts and the rest queue behind it, so the paused song
        comes back after the WHOLE playlist. That is the deliberate call, and the
        confirmation both states it and names the one command that undoes it."""
        mock_ctx.voice_client = paused_vc(mock_ctx)
        mp = self._paused_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        mock_ctx.message.add_reaction = AsyncMock()
        # Distinct sentinel, not tracks[0]: if the URL ever stops parsing as a
        # playlist, _resolve_interjection_source falls through to queue_source, and
        # the identity assertion below catches it. (Stubbing it at all is also
        # a network guard — an unstubbed one runs a real yt-dlp extraction.)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=fell-through",
                title="X",
                requester=mock_ctx.author,
            )
        )
        url = "https://www.youtube.com/playlist?list=PLrEnWoR732-BHrPp_Pm8_VleD68f9s14-"

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

        mp.interject.assert_awaited_once()
        head = mp.interject.await_args.args[0]
        assert (head.webpage_url, head.interjected) == (tracks[0].webpage_url, True)
        assert list(mp.interject.await_args.kwargs["follow_on"]) == tracks[1:]
        sent = mock_ctx.send.await_args_list + mock_ctx.send.call_args_list
        notices = [
            c.kwargs["embed"].description
            for c in sent
            if c.kwargs.get("embed") is not None
        ]
        # TWO, not three: the head is playing now, and a playing song has no queue
        # object — its entry was LPOPed at start — so -remove cannot reach it.
        # Counting it would offer an undo that leaves the interrupting track behind.
        assert any("**2** songs" in (d or "") for d in notices), notices
        assert any("-remove" in (d or "") for d in notices), notices
        assert any("`-skip`" in (d or "") for d in notices), notices

    async def test_a_cold_start_beats_the_next_flag_to_the_placement(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-p --next` on a disconnected bot is a COLD_FRONT, not a NEXT. Both
        front-insert; the difference is the reply: COLD_FRONT sends the resume
        notice, the only thing naming the song about to start (the gate is shut, so
        no NP block yet), where "Playing next" would be true of nothing."""
        mock_ctx.voice_client = None
        fake_qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )
        play_pipeline.queue_source = AsyncMock(return_value=fake_qobj)
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Any) -> asyncio.Future[None]:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)  # what a real join leaves
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--next test"
            )

        single_call = play_pipeline.enqueue_single.await_args
        assert single_call is not None
        assert single_call.kwargs["placement"] is Placement.COLD_FRONT

    async def test_next_playlist_inserts_all_tracks_through_queue_put_next(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`--next` takes a playlist in FULL. queue_put_next rather than
        queue_put_front because a song IS playing here — the loop's prefetch holds a
        claim a plain front-insert would land behind, and the playlist would start
        one song late."""
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        source = YTSource(
            url="https://yt.com/playlist?list=X", type=SourceType.PLAYLIST
        )
        mp = mock_mp()
        mock_ctx.message.add_reaction = AsyncMock()

        await play_pipeline.enqueue_playlist(
            mock_ctx,
            source,
            ResolvedPlaylist(tracks=tracks),
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            **_ANALYTICS,
            origin=_ORIGIN,
            cog=music_bot,
        )

        mp.queue_put_next.assert_awaited_once()
        queued = mp.queue_put_next.await_args.args[0]
        assert [t.webpage_url for t in queued] == [t.webpage_url for t in tracks]
        assert mp.queue_put_next.await_args.kwargs == {"prefetch": False}
        mp.queue_put.assert_not_awaited()
        mp.queue_put_front.assert_not_awaited()
        # Said, not implied: "Queued playlist" alone reads as "at the back".
        assert "plays next" in mock_ctx.send.call_args.kwargs["embed"].title

    async def test_the_front_warm_puts_its_back_fill_into_the_queue(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The head is queued before the warm runs, so what the warm learned goes
        into the queue's slot for it rather than onto an object nothing holds.
        Driven through a REAL queue: replace_item matches by identity, and the
        rebase put copies in, so a warm handed the pre-rebase list swaps nothing
        and a mocked queue would take the miss without a word."""
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(2)
        ]
        source = YTSource(
            url="https://yt.com/playlist?list=X", type=SourceType.PLAYLIST
        )
        mp = mock_mp()
        queue = GuildQueue(MagicMock(spec=discord.Guild), None)
        mp.queue = queue
        mp.queue_put_next = AsyncMock(
            side_effect=lambda items, **_: seed_queue(queue, *items)
        )
        mock_ctx.message.add_reaction = AsyncMock()
        filled = dataclasses.replace(tracks[0], duration=180)

        with patch.object(YTDL, "prefetch_stream", new=AsyncMock(return_value=filled)):
            await play_pipeline.enqueue_playlist(
                mock_ctx,
                source,
                ResolvedPlaylist(tracks=tracks),
                mp,
                admit(music_bot, mock_ctx, mp),
                placement=Placement.NEXT,
                **_ANALYTICS,
                origin=_ORIGIN,
                cog=music_bot,
            )

        assert queue.display_items()[0] is filled
        assert tracks[0].duration is None, "the caller's object was written"

    async def test_a_front_warm_that_produced_nothing_leaves_the_slot_alone(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """prefetch_stream answers None when an extraction was attempted and
        produced nothing — there is no back-fill to swap in. Swapping anyway puts
        that None in the queue, where the head is what the loop plays next."""
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(2)
        ]
        source = YTSource(
            url="https://yt.com/playlist?list=X", type=SourceType.PLAYLIST
        )
        mp = mock_mp()
        queue = GuildQueue(MagicMock(spec=discord.Guild), None)
        mp.queue = queue
        mp.queue_put_next = AsyncMock(
            side_effect=lambda items, **_: seed_queue(queue, *items)
        )
        mock_ctx.message.add_reaction = AsyncMock()

        with patch.object(YTDL, "prefetch_stream", new=AsyncMock(return_value=None)):
            await play_pipeline.enqueue_playlist(
                mock_ctx,
                source,
                ResolvedPlaylist(tracks=tracks),
                mp,
                admit(music_bot, mock_ctx, mp),
                placement=Placement.NEXT,
                **_ANALYTICS,
                origin=_ORIGIN,
                cog=music_bot,
            )

        head = queue.display_items()[0]
        assert isinstance(head, QueueObject)
        assert head.webpage_url == tracks[0].webpage_url

    @pytest.mark.parametrize(
        "placement,warmed",
        [
            (Placement.NEXT, True),
            (Placement.TAIL, False),
            (Placement.COLD_FRONT, False),
        ],
    )
    async def test_only_a_next_playlist_warms_its_first_track(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        placement: Placement,
        warmed: bool,
    ) -> None:
        """The bulk enqueue warms nothing, which is wrong for the head under
        `--next`: queue_put_next just killed the loop's one-ahead prefetch, so the
        song promised to play next would pay a full in-band extraction at the
        handoff. The HEAD only — N extractions mint URLs that expire first."""
        tracks = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title=f"Track {i}",
                requester=mock_ctx.author,
            )
            for i in range(3)
        ]
        source = YTSource(
            url="https://yt.com/playlist?list=X", type=SourceType.PLAYLIST
        )
        mp = mock_mp()
        mock_ctx.message.add_reaction = AsyncMock()

        with patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()) as warm:
            await play_pipeline.enqueue_playlist(
                mock_ctx,
                source,
                ResolvedPlaylist(tracks=tracks),
                mp,
                admit(music_bot, mock_ctx, mp),
                placement=placement,
                **_ANALYTICS,
                origin=_ORIGIN,
                cog=music_bot,
            )

        assert warm.await_count == (1 if warmed else 0)
        if warmed:
            warmed_call = warm.await_args
            assert warmed_call is not None
            assert warmed_call.args[0].webpage_url == tracks[0].webpage_url

    @pytest.mark.parametrize("placement", list(Placement))
    async def test_only_a_cold_front_builds_a_resume_notice(
        self, music_bot: MusicBot, mock_ctx: MagicMock, placement: Placement
    ) -> None:
        """Why placement is a value and not a `front: bool`: build_resume_notice_embed
        ("N songs from the previous session resume after it") is true only for a
        disconnected bot waking a persisted queue, and it renders only when the
        queue is non-empty — exactly the case a warm front-insert would get wrong."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )
        mp = mock_mp(qsize=3)
        mock_ctx.message.add_reaction = AsyncMock()

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=placement,
            cog=music_bot,
        )

        assert mp.build_resume_notice_embed.called is (
            placement is Placement.COLD_FRONT
        )

    async def test_next_inserts_through_queue_put_next_and_names_what_it_waits_on(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """queue_put_next, not queue_put_front: the loop's prefetch holds a claim a
        plain front-insert lands behind, and the song would play second under a
        "next" embed. Its start time is the one its own slot earns."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Urgent", requester=mock_ctx.author
        )
        mp = mock_mp(qsize=3)
        mp.current_song = MagicMock(title="Current Banger")
        mp.queued_eta = MagicMock(return_value="**<t:1790000180:t>**")
        mock_ctx.message.add_reaction = AsyncMock()
        mock_ctx.voice_client = connected_vc(mock_ctx)

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            cog=music_bot,
        )

        (queued,) = mp.queue_put_next.await_args.args
        assert queued.webpage_url == qobj.webpage_url
        assert queued.queue_position == 1
        mp.queue_put.assert_not_awaited()
        mp.queue_put_front.assert_not_awaited()
        mp.build_queued_song_embed.assert_not_called()
        embed = mock_ctx.send.call_args.kwargs["embed"]
        assert "Playing next" in embed.title
        assert "Urgent" in embed.title
        assert embed.description.endswith(
            "Plays after **Current Banger**.\nEst. playing at **<t:1790000180:t>**"
        )
        # By identity: the real lookup finds the entry the queue holds by `is`.
        assert mp.queued_eta.call_args.args[0] is queued

    async def test_next_says_playback_is_paused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`--next` deliberately does NOT interject a paused song, so the bot stays
        silent afterwards. Nothing else in the response would explain that."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Urgent", requester=mock_ctx.author
        )
        mp = mock_mp()
        mp.current_song = MagicMock(title="Paused Song")
        mock_ctx.message.add_reaction = AsyncMock()
        vc = in_authors_channel(MagicMock(spec=discord.VoiceClient), mock_ctx)
        vc.is_paused.return_value = True
        mock_ctx.voice_client = vc

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            cog=music_bot,
        )

        description = mock_ctx.send.call_args.kwargs["embed"].description
        assert "-resume" in description
        assert "Est. playing at" not in description

    async def test_next_on_an_idle_bot_says_it_starts_now(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """With nothing playing there is nothing to be next to — a front insert
        into an empty queue IS an append, which is what lets `--next` need no
        special case for an idle bot."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Urgent", requester=mock_ctx.author
        )
        mp = mock_mp()
        mp.current_song = None
        mock_ctx.message.add_reaction = AsyncMock()
        mock_ctx.voice_client = connected_vc(mock_ctx)

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            cog=music_bot,
        )

        assert "starts now" in mock_ctx.send.call_args.kwargs["embed"].description

    async def test_next_during_the_handoff_does_not_claim_to_start_now(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """loop() nulls the prefetch slot BEFORE it assigns current_song, and the
        claim stays open until the commit; in that window put_front lands the song
        behind the one about to start, while a confirmation reading current_song
        alone would say it starts now."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Urgent", requester=mock_ctx.author
        )
        mp = mock_mp()
        mp.current_song = None
        mp.queue.claim_outstanding = MagicMock(return_value=True)
        mock_ctx.message.add_reaction = AsyncMock()
        mock_ctx.voice_client = connected_vc(mock_ctx)

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            cog=music_bot,
        )

        description = mock_ctx.send.call_args.kwargs["embed"].description
        assert "starts now" not in description
        assert "Plays after the song starting now." in description

    async def test_a_long_title_cannot_400_the_confirmation(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Discord rejects the WHOLE send past 256 title chars, and qobj.title is
        yt-dlp metadata from arbitrary sites — not just YouTube's 100-char ceiling.
        Unguarded, `-p --next <long-titled video>` queues the song and then reports
        nothing at all."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="T" * 400, requester=mock_ctx.author
        )
        mp = mock_mp()
        mp.current_song = None
        mock_ctx.message.add_reaction = AsyncMock()
        mock_ctx.voice_client = connected_vc(mock_ctx)

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            placement=Placement.NEXT,
            cog=music_bot,
        )

        assert len(mock_ctx.send.call_args.kwargs["embed"].title) <= 256

    def test_the_front_insert_depth_counts_an_open_claim(self) -> None:
        """Same window, on the number that goes to Postgres forever: the song is
        queued behind the one about to play, so the ask-time depth is 1. Reading
        current_song alone recorded 0 — an insert that waited behind nothing."""
        mp = mock_mp()
        mp.current_song = None
        mp.queue.claim_outstanding = MagicMock(return_value=True)

        assert play_pipeline.front_insert_depth(mp) == 1

    async def test_the_note_survives_the_repin_path(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The re-hosted block's card says nothing about a collection's tail, so
        the note takes the message the confirmation would have carried it in."""
        mock_ctx.voice_client = in_authors_channel(
            MagicMock(spec=discord.VoiceClient), mock_ctx
        )
        mock_ctx.voice_client.is_playing.return_value = True
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
        )
        mp = self._playing_mp(head=qobj)

        await play_pipeline.enqueue_single(
            mock_ctx,
            qobj,
            mp,
            admit(music_bot, mock_ctx, mp),
            note="3 more follow",
            cog=music_bot,
        )

        mp.repin_now_playing.assert_awaited_once()
        mp.build_queued_song_embed.assert_not_called()
        assert "3 more follow" in mock_ctx.send.await_args.kwargs["embed"].description


def _gated_resolve(qobj: QueueObject, gate: asyncio.Event) -> AsyncMock:
    """A queue_source that resolves `qobj` once `gate` is set."""

    async def _resolve(*_a: Any, **_kw: Any) -> QueueObject:
        await gate.wait()
        return qobj

    return AsyncMock(side_effect=_resolve)


def _holding_mp() -> MagicMock:
    """mock_mp() whose defer_playback really counts holds, for the cold-start
    tests: _abandon_cold_start reads playback_holds, and two participants must
    see each other's."""
    mp = mock_mp()
    mp.playback_holds = 0

    @contextlib.asynccontextmanager
    async def _hold() -> AsyncIterator[None]:
        mp.playback_holds += 1
        try:
            yield
        finally:
            mp.playback_holds -= 1

    mp.defer_playback = MagicMock(side_effect=_hold)
    return mp


async def _stalled_put(*_a: Any, **_k: Any) -> None:
    """A put against a Redis that accepts and never answers."""
    await asyncio.sleep(5)


class TestResolveThenPlace:
    """Requests resolve together and insert one at a time, each where the queue
    is when its own resolve finishes."""

    def _warm(self, music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        return mp

    async def test_requests_resolve_concurrently(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        gate = asyncio.Event()
        play_pipeline.queue_source = _gated_resolve(song(1, mock_ctx), gate)

        with no_typing("src.commands.play.background_typing"):
            tasks = [
                asyncio.create_task(
                    command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
                )
                for n in (1, 2)
            ]
            await settle()
            # Both are inside the resolver; neither has placed.
            assert play_pipeline.queue_source.await_count == 2
            mp.queue_put.assert_not_awaited()
            assert len(music_bot._plays._guilds[play_key(mock_ctx)].inflight) == 2

            gate.set()
            await asyncio.gather(*tasks)

        assert mp.queue_put.await_count == 2
        assert not music_bot._plays._guilds

    async def test_a_short_resolve_places_before_a_long_one(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Decision 2.1: no ticket order. The song asked second lands first when
        the collection asked first is still extracting."""
        mp = self._warm(music_bot, mock_ctx)
        slow_gate = asyncio.Event()
        slow, fast = song(1, mock_ctx), song(2, mock_ctx)

        async def _resolve(_ctx: Any, _source: Any, **_kw: Any) -> QueueObject:
            if _kw["origin"] == "slow":
                await slow_gate.wait()
                return slow
            return fast

        play_pipeline.queue_source = AsyncMock(side_effect=_resolve)

        with no_typing("src.commands.play.background_typing"):
            first = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="slow")
            )
            await settle()
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="fast")
            assert mp.queue_put.await_args.args[0].webpage_url == fast.webpage_url
            slow_gate.set()
            await first

        assert [c.args[0].webpage_url for c in mp.queue_put.await_args_list] == [
            fast.webpage_url,
            slow.webpage_url,
        ]

    async def test_the_reply_is_sent_outside_the_lock(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A 429 on the channel must not hold every other -play in the guild: the
        confirmation goes out after the lock is released."""
        mp = self._warm(music_bot, mock_ctx)
        mp.queue.qsize = MagicMock(return_value=3)  # so a confirmation is sent
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        send_gate = asyncio.Event()
        sends = 0

        async def _blocked_send(**_kw: Any) -> None:
            nonlocal sends
            sends += 1
            if sends == 1:
                await send_gate.wait()

        mock_ctx.send = AsyncMock(side_effect=_blocked_send)

        with no_typing("src.commands.play.background_typing"):
            first = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            )
            await settle()
            assert sends == 1  # stuck in its reply
            assert not music_bot._plays._guilds[play_key(mock_ctx)].lock.locked()
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="b")
            assert mp.queue_put.await_count == 2  # placed behind a blocked reply
            send_gate.set()
            await first

    async def test_the_confirmation_is_rendered_outside_the_lock(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Only the put and the depth on it belong under the hold. Rendering an
        "Est. playing at" walks the whole queue, and the hold is shared by every
        -play in the guild — under it, one long queue's walk is time every sibling
        spends waiting for a lock it is not using."""
        mp = self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        held: list[bool] = []

        def _eta(*_a: Any, **_k: Any) -> str:
            plays = music_bot._plays._guilds[play_key(mock_ctx)]
            held.append(plays.lock.locked())
            return "soon"

        mp.build_queued_song_embed = MagicMock(side_effect=_eta)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_awaited_once()  # it did place, so the ETA was rendered
        assert held == [False]

    async def test_a_refusal_is_sent_outside_the_lock(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mock_ctx.author.voice = None  # left during the resolve
        send_gate = asyncio.Event()

        async def _blocked_send(**_k: Any) -> None:
            await send_gate.wait()

        mock_ctx.send = AsyncMock(side_effect=_blocked_send)

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            )
            await settle()
            mock_ctx.send.assert_awaited_once()
            assert not music_bot._plays._guilds[play_key(mock_ctx)].lock.locked()
            send_gate.set()
            await task

        mp.queue_put.assert_not_awaited()

    async def test_a_served_request_records_resolve_and_place_wait(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))

        with no_typing("src.commands.play.background_typing"), recording_span() as span:
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["play.inflight"] == 1
        assert recorded["play.resolve_secs"] >= 0
        assert recorded["play.place_wait_secs"] >= 0
        assert "play.declined" not in recorded
        assert "play.dropped_by" not in recorded

    async def test_the_place_timeout_reports_and_releases(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A Redis stall inside the put: the request reports, the lock is free
        for the next one, and nothing else is sent."""
        mp = self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put = AsyncMock(side_effect=_stalled_put)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mock_ctx.send.assert_awaited_once()
        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "queue is busy" in text
        # queue_put appends to the deque BEFORE it awaits the mirror, so a stall
        # here may well have queued the song. Claiming it did not, and inviting a
        # retry, is what mints the duplicate.
        assert "wasn't queued" not in text
        assert "-queue" in text
        assert not music_bot._plays._guilds  # retired, lock gone with it

    async def test_a_cold_start_that_stalls_at_the_insert_is_abandoned(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        play_cmd.abandon_cold_start = AsyncMock()
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put_front = AsyncMock(side_effect=_stalled_put)

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        play_cmd.abandon_cold_start.assert_awaited_once()
        assert "queue is busy" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_a_stalled_tail_does_not_disconnect_what_its_siblings_queued(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The hold is one Redis round trip long, so a guild bursting to the
        admission cap serializes that many and the last request can spend its whole
        budget waiting. Torn down there, one refusal disconnects a joined session
        and takes every song the other fifteen placed with it."""
        mock_ctx.voice_client = None
        mp = mock_mp(qsize=3)  # siblings placed while this one waited
        music_bot.get_mp = MagicMock(return_value=mp)
        play_cmd.abandon_cold_start = AsyncMock()
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put_front = AsyncMock(side_effect=_stalled_put)

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        play_cmd.abandon_cold_start.assert_not_awaited()
        assert "queue is busy" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_a_refused_tail_does_not_disconnect_either(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The other late exit, reached by a verdict rather than a clock. Same
        session, same siblings, same reason not to take it down."""
        mock_ctx.voice_client = None
        mp = mock_mp(qsize=3)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_cmd.abandon_cold_start = AsyncMock()
        gate = asyncio.Event()

        async def _slow(*_a: Any, **_k: Any) -> QueueObject:
            await gate.wait()
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_slow)

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            )
            await settle()
            mock_ctx.author.voice = None  # left while it resolved
            gate.set()
            await task

        mp.queue_put_front.assert_not_awaited()
        play_cmd.abandon_cold_start.assert_not_awaited()

    async def test_a_connection_lost_mid_resolve_is_still_torn_down(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The other half of the guard. A queue with songs in it is only a reason
        to stay if there is still a connection to play them over: released with
        none, the loop fails its `vc` assertion once per restored song while Redis
        keeps every entry, and the next restore does it again."""
        mock_ctx.voice_client = None
        mp = mock_mp(qsize=3)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_cmd.abandon_cold_start = AsyncMock()
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put_front = AsyncMock(side_effect=_stalled_put)

        async def _join(*_a: Any, **_k: Any) -> None:
            vc = connected_vc(mock_ctx)
            # Connected for the post-join check, gone by the time the stall asks:
            # a kick between the handshake and the lock.
            vc.is_connected = MagicMock(side_effect=[True, False])
            mock_ctx.voice_client = vc

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        play_cmd.abandon_cold_start.assert_awaited_once()

    async def test_a_stall_waiting_for_the_lock_says_the_song_is_absent(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The timeout is outer to the lock: a request parked behind a stalled sibling
        gives up on its own clock, and having never acquired the lock it wrote
        nothing, so this half may say so (the put-stall half may not)."""
        mp = self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        plays = _GuildPlays()
        music_bot._plays._guilds[play_key(mock_ctx)] = plays
        await plays.lock.acquire()  # a sibling holds it and never returns

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_not_awaited()
        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "queue is busy" in text
        assert "wasn't queued" in text  # nothing was written, so it may say so
        plays.lock.release()

    async def test_an_author_who_left_during_the_resolve_does_not_place(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)

        async def _leave(*_a: Any, **_kw: Any) -> QueueObject:
            mock_ctx.author.voice = None
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_leave)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_not_awaited()
        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "not connected to a voice channel" in text

    async def test_queue_position_is_the_depth_at_place(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Decision 2.3. Two asks read the same depth; two inserts do not."""
        mp = self._warm(music_bot, mock_ctx)
        placed: list[QueueObject] = []

        async def _put(obj: Any, **_k: Any) -> None:
            placed.append(obj)

        mp.queue_put = AsyncMock(side_effect=_put)
        mp.enqueue_depth = MagicMock(side_effect=lambda: 4 + len(placed))
        gate = asyncio.Event()
        songs = iter([song(1, mock_ctx), song(2, mock_ctx)])

        async def _resolve(*_a: Any, **_kw: Any) -> QueueObject:
            await gate.wait()
            return next(songs)

        play_pipeline.queue_source = AsyncMock(side_effect=_resolve)

        with no_typing("src.commands.play.background_typing"):
            tasks = [
                asyncio.create_task(
                    command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
                )
                for n in (1, 2)
            ]
            await settle()
            gate.set()
            await asyncio.gather(*tasks)

        assert [q.queue_position for q in placed] == [4, 5]

    async def test_now_interjects_without_waiting_for_a_collection(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The lane plan's §12 row 3, removed rather than accepted: --now lands
        while the collection asked before it is still resolving."""
        mp = self._warm(music_bot, mock_ctx)
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Old",
                resume_position=10,
                was_paused=False,
                returns_paused=False,
            )
        )
        gate = asyncio.Event()
        play_pipeline.queue_source = _gated_resolve(song(1, mock_ctx), gate)
        play_pipeline._resolve_interjection_source = AsyncMock(
            return_value=(song(2, mock_ctx), [])
        )

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            collection = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="list")
            )
            await settle()
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now x")
            mp.interject.assert_awaited_once()
            assert not collection.done()
            gate.set()
            await collection

    async def test_a_cold_start_records_the_join_wait_separately(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Folded into play.resolve_secs, the cold-start half of any "split the
        resolve by ytdl.flat" reading is a voice handshake wearing an extraction's
        name — and a cold start is a large share of plays."""
        mock_ctx.voice_client = None
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        play_pipeline.enqueue_single = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mock_mp())

        loop = asyncio.get_event_loop()
        join_task = loop.create_future()
        join_task.set_result(None)

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)
            return join_task

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            recording_span() as span,
            patch("asyncio.create_task", side_effect=fake_create_task),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["play.resolve_secs"] >= 0
        assert recorded["play.join_wait_secs"] >= 0

    def test_the_place_bound_outlives_the_start_write_it_waits_behind(self) -> None:
        """A song start holds the queue mutex for up to _START_WRITE_TIMEOUT against a
        Redis that accepts and stalls, and every placing request in that guild waits
        behind it. Equal bounds expire together, so the placer would report a stall at
        the instant the mutex it wanted was about to free."""
        assert PLACE_TIMEOUT_SECS > _START_WRITE_TIMEOUT

    async def test_a_place_waiting_out_a_held_lock_lands_rather_than_stalls(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """What that margin buys, at the real bound: a request parked on the lock for
        as long as a stalled start can hold it still places when the lock frees."""
        mp = mock_mp()
        holder = admit(music_bot, mock_ctx, mp)
        waiter = admit(music_bot, mock_ctx, mp)
        # Event-driven rather than timed: the assertion is that the waiter did not
        # give up, and a sleep long enough to prove that would be a slow flake.
        finish_the_put = asyncio.Event()

        async def _hold() -> None:
            async with music_bot._plays.place(holder):
                await finish_the_put.wait()

        held = asyncio.ensure_future(_hold())
        await asyncio.sleep(0)  # the holder takes the lock first

        async def _wait_and_place() -> PlaceResult:
            async with music_bot._plays.place(waiter) as result:
                pass
            return result

        parked = asyncio.ensure_future(_wait_and_place())
        for _ in range(3):
            await asyncio.sleep(0)
        assert not parked.done()  # genuinely blocked on the lock

        finish_the_put.set()
        await held
        assert (await parked).placed
        assert waiter.placed


class TestPlacementRevalidation:
    """What the insert re-checks, and what a command can still take back."""

    def _resolving(
        self, music_bot: MusicBot, mock_ctx: MagicMock, gate: asyncio.Event
    ) -> MagicMock:
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)

        async def _slow(*_a: Any, **_k: Any) -> QueueObject:
            await gate.wait()
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_slow)
        return mp

    async def test_a_now_whose_author_changed_channels_does_not_place(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """validate_commands gates --now on the bot's own channel, because it stops
        what that channel is hearing. The re-check after the resolve has to carry
        the same queue_control, or walking to another channel during a 1-99s
        extraction buys an exemption the command never had."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.current_song = None

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now x")
            )
            await settle()
            mock_ctx.author.voice.channel = MagicMock(spec=discord.VoiceChannel)
            gate.set()
            await task

        mp.queue_put_next.assert_not_awaited()
        mp.interject.assert_not_called()  # bare Mock: no await-flavoured assert
        assert (
            "already being used" in mock_ctx.send.await_args.kwargs["embed"].description
        )

    async def test_a_plain_play_keeps_its_exemption(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Queueing into a session running elsewhere costs its listeners nothing,
        so -play alone is exempt at dispatch and must stay exempt here."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="x")
            )
            await settle()
            mock_ctx.author.voice.channel = MagicMock(spec=discord.VoiceChannel)
            gate.set()
            await task

        mp.queue_put.assert_awaited_once()

    async def test_remove_reaches_a_request_still_resolving(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The window this branch opened: a resolve runs to 99s, and the argument
        the user is taking back is the one they just typed. Matched by origin, the
        way the queue matches it."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(removed=[], positions=[], mode=RemoveMode.ITEM)
        )

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="Bad Song")
            )
            await settle()
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle="bad song"
            )
            gate.set()
            await task

        mp.queue_put.assert_not_awaited()
        said = [
            c.kwargs["embed"].description or ""
            for c in mock_ctx.send.await_args_list
            if c.kwargs.get("embed") is not None
        ]
        assert any("Stopped 1 request that was still loading" in t for t in said), said
        assert any("`-remove` ran while it was resolving" in t for t in said), said

    async def test_remove_leaves_an_unrelated_request_alone(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(removed=[], positions=[], mode=RemoveMode.ITEM)
        )

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="Keep This")
            )
            await settle()
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle="something else"
            )
            gate.set()
            await task

        mp.queue_put.assert_awaited_once()

    async def test_a_request_below_the_removals_tier_survives(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A removal takes ONE tier, and the in-flight set is filtered by the same
        one. Here the queue matched the paste exactly (ORIGIN) while the resolving
        request only names the same video by another spelling (ITEM) — undoing
        one's own paste must not cancel someone else's request. The mutation this
        kills is filtering the in-flight set on "matched at all"."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        typed = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        mp.removal_tier = MagicMock(return_value=RemoveMode.ORIGIN)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[song(2, mock_ctx)], positions=[1], mode=RemoveMode.ORIGIN
            )
        )

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=typed)
            )
            await settle()
            # The same video, spelled differently: ITEM, which is weaker than the
            # ORIGIN the queue reached.
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle="https://youtu.be/dQw4w9WgXcQ"
            )
            gate.set()
            await task

        mp.queue_put.assert_awaited_once()
        said = [
            c.kwargs["embed"].description or ""
            for c in mock_ctx.send.await_args_list
            if c.kwargs.get("embed") is not None
        ]
        assert not any("still loading" in t for t in said), said

    async def test_a_song_link_never_drops_a_collection_still_loading(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A playlist takes up to 99s to read, and a request's contents are
        exactly what it has not resolved yet — so one song's link cannot be
        allowed to judge it. The mutation this kills is letting ITEM reach a
        request that names a collection."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.removal_tier = MagicMock(return_value=None)  # nothing queued yet
        # The hardest shape: the request names the video AND the list it expands,
        # so only the collection half may keep it from being reached at ITEM.
        asked = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLtest1234567"

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=asked)
            )
            await settle()
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle="https://youtu.be/dQw4w9WgXcQ"
            )
            gate.set()
            await task

        mp.queue_remove.assert_not_called()
        mp.queue_put.assert_awaited_once()  # it survived and placed

    async def test_the_collection_link_drops_a_collection_still_loading(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The one input that names a collection in both states at once: a
        re-spelling of the link cannot match what was typed, so the tier comes
        from the request's own parse."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.removal_tier = MagicMock(return_value=None)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[], positions=[], mode=RemoveMode.COLLECTION
            )
        )
        playlist = "https://www.youtube.com/playlist?list=PLtest1234567"

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=playlist)
            )
            await settle()
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle=f"{playlist}&si=copied"
            )
            gate.set()
            await task

        mp.queue_put.assert_not_awaited()
        said = [
            c.kwargs["embed"].description or ""
            for c in mock_ctx.send.await_args_list
            if c.kwargs.get("embed") is not None
        ]
        assert any("Stopped 1 request that was still loading" in t for t in said), said

    async def test_a_song_link_takes_a_queued_copy_while_its_collection_loads(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The song's link names the collection that is still loading, and that
        collection is not judged: it neither shields a copy of the song queued on
        its own nor is dropped. The mutation this kills is scoring the loading
        collection at ITEM_IN_COLLECTION, which would outrank the queued copy and
        drop the whole collection instead."""
        gate = asyncio.Event()
        mp = self._resolving(music_bot, mock_ctx, gate)
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[song(2, mock_ctx)], positions=[1], mode=RemoveMode.ITEM
            )
        )

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(
                    music_bot,
                    mock_ctx,
                    url="https://www.youtube.com/playlist?list=PLtest1234567",
                )
            )
            await settle()
            await command_callback(MusicBot.remove)(
                music_bot,
                mock_ctx,
                needle="https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLtest1234567",
            )
            gate.set()
            await task

        remove.assert_awaited_once()
        assert remove.await_args is not None
        assert remove.await_args.args[1] is RemoveMode.ITEM
        mp.queue_put.assert_awaited_once()  # the collection survived

    async def test_remove_waits_for_a_request_that_is_placing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A placed request has left the set scan() reads, and its put can still be
        waiting on the queue mutex behind a shuffle or a song start: for that stretch
        its songs are in neither place -remove scores. So it scores between puts.
        The mutation this kills is scoring outside the place lock."""
        resolved, landed = asyncio.Event(), asyncio.Event()
        resolved.set()
        mp = self._resolving(music_bot, mock_ctx, resolved)

        async def _put(*_a: Any, **_k: Any) -> None:
            await landed.wait()

        mp.queue_put = AsyncMock(side_effect=_put)
        mp.removal_tier = MagicMock(
            side_effect=lambda _n: RemoveMode.ORIGIN if landed.is_set() else None
        )
        mp.queue_remove = took = AsyncMock(
            return_value=RemoveOutcome(
                removed=[song(1, mock_ctx)], positions=[1], mode=RemoveMode.ORIGIN
            )
        )

        with no_typing("src.commands.play.background_typing"):
            play = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="Bad Song")
            )
            await settle()
            assert music_bot._plays.scan(play_key(mock_ctx)) == []  # placed
            remove = asyncio.create_task(
                command_callback(MusicBot.remove)(
                    music_bot, mock_ctx, needle="Bad Song"
                )
            )
            await settle()
            mp.removal_tier.assert_not_called()
            landed.set()
            await asyncio.gather(play, remove)

        took.assert_awaited_once()
        assert took.await_args is not None
        assert took.await_args.args[1] is RemoveMode.ORIGIN

    async def test_a_placed_request_is_not_reported_as_dropped(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """PlayRegistry.retire runs in play()'s finally, AFTER the confirmation is sent, so
        a request whose song is already queued is still in the registry. Stamping it
        names it in -clear's own dropped field beside the song it just cleared."""
        mp = mock_mp(3)  # something queued, so a confirmation is actually sent
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        gate = asyncio.Event()

        async def _slow_send(*_a: Any, **_k: Any) -> MagicMock:
            await gate.wait()
            return MagicMock()

        # Blocked BEFORE the task starts, so it parks after the put and before
        # the retire: exactly the window where a placed request is still listed.
        mock_ctx.send = AsyncMock(side_effect=_slow_send)
        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="queued one")
            )
            await settle()
            mp.queue_put.assert_awaited_once()  # it placed
            assert music_bot._plays._guilds[
                play_key(mock_ctx)
            ].inflight  # and is listed
            dropped = music_bot._plays.inflight(play_key(mock_ctx), "clear")
            gate.set()
            await task

        assert dropped == []  # no command can take it back now

    async def test_a_cold_start_refused_at_the_lock_is_torn_down(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The join already put the bot in the channel. Every other exit tears it
        down; without this one it sits in an empty channel until the 300s idle."""
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()
        play_cmd.abandon_cold_start = AsyncMock()
        gate = asyncio.Event()

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        async def _slow(*_a: Any, **_k: Any) -> QueueObject:
            await gate.wait()
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_slow)
        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="x")
            )
            await settle()
            mock_ctx.author.voice = None  # left while it resolved
            gate.set()
            await task

        mp.queue_put_front.assert_not_awaited()
        play_cmd.abandon_cold_start.assert_awaited()

    async def test_a_failed_reaction_does_not_fail_a_queued_song(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Send Messages without Add Reactions is a common split, and by the time
        the reaction runs the song is IN the queue. Raising there renders "Failed
        to queue song" over a song that plays."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mock_ctx.message.add_reaction = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "no reactions")
        )

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_awaited_once()
        for call_ in mock_ctx.send.await_args_list:
            embed = call_.kwargs.get("embed")
            assert embed is None or "Failed to queue" not in (embed.title or "")

    async def test_a_body_timeout_is_not_reported_as_a_stalled_queue(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """_place catches TimeoutError, which since 3.11 IS asyncio.TimeoutError.
        Anything inside the body raising one — a nested wait_for, a guard added
        later — would otherwise be reclassified as a Redis stall."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put = AsyncMock(side_effect=TimeoutError("someone else's deadline"))

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        text = mock_ctx.send.await_args.kwargs["embed"].description or ""
        assert "queue is busy" not in text
        assert "Failed to queue song" in (
            mock_ctx.send.await_args.kwargs["embed"].title or ""
        )


class TestPlayShowsTyping:
    async def test_the_body_runs_inside_the_typing_indicator(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Every other -play test patches background_typing away, so deleting the
        `async with` leaves the suite green and the bot silent for the 1-99s a
        resolve takes."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        entered: list[str] = []

        @contextlib.asynccontextmanager
        async def _typing(_ctx: Any) -> AsyncIterator[None]:
            entered.append("typing")
            yield

        with patch("src.commands.play.background_typing", new=_typing):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        assert entered == ["typing"]


class TestTheSlowNoticeIsTheServers:
    """-play reads its server's slow-notice as it enters the notice: synchronously,
    from GuildSettings' cache."""

    @pytest.mark.parametrize(
        ("stored", "delay"), [(None, 6.0), (20.0, 20.0), (OFF_SECS, None)]
    )
    async def test_the_notice_is_handed_the_servers_delay(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        stored: Optional[float],
        delay: Optional[float],
    ) -> None:
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        if stored is not None:
            await music_bot.guild_settings.write(
                mock_ctx.guild.id, GuildConfig(slow_notice_secs=stored)
            )
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice") as notice,
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
        notice.assert_called_once()
        assert notice.call_args.kwargs["delay"] == delay

    async def test_the_notice_still_posts_when_the_store_stalls(
        self, music_bot_with_redis: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A stalled Redis holds each call for its socket timeout and the pool's
        retries. The delay comes from the cache, so a Redis that accepts and never
        answers holds neither the request nor its notice."""
        cog = music_bot_with_redis
        mock_ctx.voice_client = connected_vc(mock_ctx)
        cog.get_mp = MagicMock(return_value=mock_mp())
        config.play_slow_notice_secs.set_override(0.02)
        resolved = song(1, mock_ctx)

        async def _slow_resolve(*_args: Any, **_kwargs: Any) -> Any:
            await asyncio.sleep(0.1)
            return resolved

        play_pipeline.queue_source = _slow_resolve
        with (
            no_typing("src.commands.play.background_typing"),
            stalled_config_reads(),
        ):
            async with asyncio.timeout(1):
                await command_callback(MusicBot.play)(cog, mock_ctx, url="a")
        posted = [
            call.kwargs["embed"].description
            for call in mock_ctx.channel.send.await_args_list
        ]
        assert any("Still looking up" in (text or "") for text in posted)


class TestSpanDecoratorsNameTheirFunction:
    """A helper inserted between a decorator and the function it was written for
    silently inherits its span: bot.enqueue_playlist once measured a --next-only
    stream warm while the playlist enqueue itself went untraced."""

    async def test_every_tracer_decorator_wraps_the_function_it_names(self) -> None:
        import inspect
        import re

        import src.musicbot as module

        lines = inspect.getsource(module).splitlines()
        spans = [
            (i, m.group(1))
            for i, line in enumerate(lines)
            if (m := re.search(r'start_as_current_span\("bot\.([a-z_]+)"\)', line))
        ]
        assert len(spans) > 15, "the decorators moved; re-anchor this test"
        for i, name in spans:
            following = next(line.strip() for line in lines[i + 1 :] if line.strip())
            defined = re.match(r"(?:async )?def (\w+)", following)
            assert defined, (name, following)
            assert defined.group(1) in (name, f"_{name}"), (name, defined.group(1))


class TestPlaceRefuses:
    """The four checks a resolved request can fail at the lock, and what each
    side says about it."""

    def _warm(self, music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)

        # -clear on a MagicMock player: bump the generation the way clear() does.
        async def _clear() -> list[Any]:
            mp.queue.generation += 1
            return []

        mp.queue_clear = AsyncMock(side_effect=_clear)
        return mp

    async def test_clear_during_the_resolve_drops_the_request(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        gate = asyncio.Event()
        play_pipeline.queue_source = _gated_resolve(song(1, mock_ctx), gate)

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="my song")
            )
            await settle()
            await command_callback(MusicBot.clear)(music_bot, mock_ctx)
            gate.set()
            await task

        mp.queue_put.assert_not_awaited()
        # Two reports: -clear names the request it dropped, and the request
        # names the command that dropped it.
        descriptions = [
            c.kwargs["embed"].description for c in mock_ctx.send.await_args_list
        ]
        clear_embed = mock_ctx.send.await_args_list[0].kwargs["embed"]
        assert clear_embed.fields[0].name == "1 play request dropped"
        assert "my song" in clear_embed.fields[0].value
        assert any("`-clear` ran while it was resolving" in d for d in descriptions)

    async def test_clear_reports_even_when_the_queue_was_already_empty(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        admit(music_bot, mock_ctx, mp, query="pending")

        await command_callback(MusicBot.clear)(music_bot, mock_ctx)

        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "already empty" not in (embed.description or "") or embed.fields
        # The title counts what the command actually took. "Queue cleared — 0 songs
        # removed" over a field naming a dropped request contradicts itself.
        assert embed.title == "Cleared — 1 play request dropped"
        assert embed.fields[0].name == "1 play request dropped"

    async def test_clear_with_nothing_to_drop_still_says_already_empty(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        await command_callback(MusicBot.clear)(music_bot, mock_ctx)
        assert "already empty" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_stop_during_the_resolve_drops_the_request(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        gate = asyncio.Event()
        play_pipeline.queue_source = _gated_resolve(song(1, mock_ctx), gate)

        async def _cleanup(_guild: Any) -> None:
            mp.retired = True  # what cleanup() stamps before any await

        music_bot.cleanup = AsyncMock(side_effect=_cleanup)
        mock_ctx.message.add_reaction = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="my song")
            )
            await settle()
            with patch("discord.utils.get", return_value=playing_vc()):
                await command_callback(MusicBot.stop)(music_bot, mock_ctx)
            gate.set()
            await task

        mp.queue_put.assert_not_awaited()
        embeds = [c.kwargs["embed"] for c in mock_ctx.send.await_args_list]
        assert embeds[0].title == "Stopped"
        assert embeds[0].fields[0].name == "1 play request dropped"
        assert any(
            "`-stop` ran while it was resolving" in (e.description or "")
            for e in embeds
        )

    async def test_stop_drops_a_cold_start_before_there_is_a_client_to_find(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Unconditional: the voice-client check that gates the teardown does
        not gate the report, since a cold start is resolving before any client
        exists."""
        mp = self._warm(music_bot, mock_ctx)
        admit(music_bot, mock_ctx, mp, query="cold one")
        music_bot.cleanup = AsyncMock()

        with patch("discord.utils.get", return_value=None):
            await command_callback(MusicBot.stop)(music_bot, mock_ctx)

        music_bot.cleanup.assert_not_awaited()
        assert mock_ctx.send.await_args.kwargs["embed"].fields[0].name == (
            "1 play request dropped"
        )

    async def test_a_request_stop_reported_dropped_does_not_then_place(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """On this leg -stop retires no player and bumps no generation — there is
        no voice client to clean up — so the stamp is the ONLY invalidation. Left
        as a label the channel is told the request was dropped and it queues,
        joins and plays anyway."""
        mp = self._warm(music_bot, mock_ctx)
        gate = asyncio.Event()

        async def _slow(*_a: Any, **_k: Any) -> QueueObject:
            await gate.wait()
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_slow)
        music_bot.cleanup = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="cold one")
            )
            await settle()
            with patch("discord.utils.get", return_value=None):
                await command_callback(MusicBot.stop)(music_bot, mock_ctx)
            gate.set()
            await task

        music_bot.cleanup.assert_not_awaited()  # nothing was retired
        mp.queue_put.assert_not_awaited()
        mp.queue_put_front.assert_not_awaited()
        said = mock_ctx.send.await_args.kwargs["embed"].description or ""
        assert "`-stop` ran while it was resolving" in said

    async def test_a_kick_during_the_resolve_drops_the_request(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """No command stamped it, so the message names the session, not a
        command."""
        mp = self._warm(music_bot, mock_ctx)

        async def _kicked(*_a: Any, **_kw: Any) -> QueueObject:
            mp.retired = True
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_kicked)

        with no_typing("src.commands.play.background_typing"), recording_span() as span:
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_not_awaited()
        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "the session ended" in text
        span.set_attribute.assert_any_call("play.dropped_by", "session")

    @pytest.mark.parametrize("url", ["song", "--next song", "--now song"])
    async def test_a_dropped_request_never_places(
        self, music_bot: MusicBot, mock_ctx: MagicMock, url: str
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        mp.current_song = MagicMock()
        mp.interject = AsyncMock()

        async def _cleared(*_a: Any, **_kw: Any) -> Any:
            mp.queue.generation += 1
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_cleared)

        async def _cleared_pair(*_a: Any, **_kw: Any) -> Any:
            mp.queue.generation += 1
            return song(1, mock_ctx), []

        play_pipeline._resolve_interjection_source = AsyncMock(
            side_effect=_cleared_pair
        )

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

        mp.queue_put.assert_not_awaited()
        mp.queue_put_next.assert_not_awaited()
        mp.queue_put_front.assert_not_awaited()
        mp.interject.assert_not_awaited()
        assert (
            "queue was cleared" in mock_ctx.send.await_args.kwargs["embed"].description
        )

    async def test_a_dropped_collection_never_places(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._warm(music_bot, mock_ctx)
        tracks = [song(1, mock_ctx), song(2, mock_ctx)]

        async def _cleared(*_a: Any, **_kw: Any) -> ResolvedPlaylist:
            mp.queue.generation += 1
            return ResolvedPlaylist(tracks=tracks)

        play_pipeline.queue_source = AsyncMock(side_effect=_cleared)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="https://www.youtube.com/playlist?list=PLx"
            )

        mp.queue_put.assert_not_awaited()
        mock_ctx.send.assert_awaited_once()
        assert (
            "queue was cleared" in mock_ctx.send.await_args.kwargs["embed"].description
        )

    async def test_an_interjection_that_stalls_at_the_lock_reports_too(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The interject route has no gate hold to unwind; it reports the same
        notice from _play's own handler."""
        mp = self._warm(music_bot, mock_ctx)
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(side_effect=_stalled_put)
        play_pipeline._resolve_interjection_source = AsyncMock(
            return_value=(song(1, mock_ctx), [])
        )

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now x")

        assert "queue is busy" in mock_ctx.send.await_args.kwargs["embed"].description
        assert not music_bot._plays._guilds

    async def test_a_request_placed_before_the_clear_is_an_ordinary_song(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The boundary: placed means in the queue, and -clear's generation
        bump is what a later placer refuses on, not an earlier one."""
        mp = self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
        mp.queue_put.assert_awaited_once()

        await command_callback(MusicBot.clear)(music_bot, mock_ctx)
        assert not music_bot._plays._guilds  # nothing in flight to name


class TestColdStartSingleflight:
    """One -join per guild, shared by every request that found no voice client."""

    def _cold(
        self, music_bot: MusicBot, mock_ctx: MagicMock, *, join_gate: asyncio.Event
    ) -> MagicMock:
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()

        async def _join(*_a: Any, **_k: Any) -> None:
            await join_gate.wait()
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)
        return mp

    async def _two_cold_starts(
        self, music_bot: MusicBot, mock_ctx: MagicMock, join_gate: asyncio.Event
    ) -> tuple[MagicMock, list[asyncio.Task[None]]]:
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        songs = iter([song(1, mock_ctx), song(2, mock_ctx)])
        play_pipeline.queue_source = AsyncMock(
            side_effect=lambda *_a, **_k: next(songs)
        )
        tasks = [
            asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
            )
            for n in (1, 2)
        ]
        await settle()
        return mp, tasks

    async def test_two_cold_starts_share_one_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        join_gate = asyncio.Event()
        with no_typing("src.commands.play.background_typing"):
            mp, tasks = await self._two_cold_starts(music_bot, mock_ctx, join_gate)
            mock_ctx.invoke.assert_awaited_once()
            assert mp.playback_holds == 2
            join_gate.set()
            await asyncio.gather(*tasks)

        mock_ctx.invoke.assert_awaited_once()
        assert mp.queue_put_front.await_count == 2  # both ahead of the leftovers
        assert mp.playback_holds == 0
        assert not music_bot._plays._guilds

    async def _two_cold_starts_onto_a_failed_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock, join_gate: asyncio.Event
    ) -> tuple[MagicMock, list[asyncio.Task[None]]]:
        """Both requests share one join that leaves no voice client. join()
        swallows its own error into _command_error, so the task completes and the
        waiters see only its absence."""
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()

        async def _failed_join(*_a: Any, **_k: Any) -> None:
            await join_gate.wait()  # and no voice client, ever

        mock_ctx.invoke = AsyncMock(side_effect=_failed_join)
        songs = iter([song(1, mock_ctx), song(2, mock_ctx)])
        play_pipeline.queue_source = AsyncMock(
            side_effect=lambda *_a, **_k: next(songs)
        )
        tasks = [
            asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
            )
            for n in (1, 2)
        ]
        await settle()
        return mp, tasks

    async def test_a_cancelled_play_still_retires_its_slot(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """_play catches Exception, so play() only unwinds abnormally on a
        BaseException — which no test reaching the registry produced. Each leak
        costs a slot, and PLAY_INFLIGHT_MAX of them decline the guild until
        restart."""
        join_gate = asyncio.Event()
        with no_typing("src.commands.play.background_typing"):
            _, tasks = await self._two_cold_starts(music_bot, mock_ctx, join_gate)
            tasks[0].cancel()
            await settle()
            join_gate.set()
            await tasks[1]
            await settle()

        assert not music_bot._plays._guilds

    async def test_a_stale_join_callback_does_not_null_its_replacement(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A cancelled join settles a tick later and its done-callback runs with a
        replacement already installed. Clearing the slot unconditionally there
        hands the NEXT cold start an empty slot, and it spawns a second concurrent
        -join for the same guild — the one thing the singleflight exists to stop."""
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()
        gate = asyncio.Event()

        async def _join(*_a: Any, **_k: Any) -> None:
            await gate.wait()
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)
        key = play_key(mock_ctx)
        plays = music_bot._plays._guilds.setdefault(key, _GuildPlays())
        first = self._make_join(music_bot, mock_ctx, plays)
        first.cancel()
        second = self._make_join(music_bot, mock_ctx, plays)
        await settle()  # the cancelled task's callback has now run

        assert plays.join is second
        gate.set()
        with contextlib.suppress(Exception):
            await second

    @staticmethod
    def _make_join(
        music_bot: MusicBot, mock_ctx: MagicMock, plays: _GuildPlays
    ) -> asyncio.Task[Any]:
        req = PlayRequest(
            ctx=mock_ctx,
            guild_id=play_key(mock_ctx),
            query="x",
            mp=music_bot.get_mp(mock_ctx),
            generation=0,
            mode=PlayMode.NORMAL,
        )
        plays.inflight.append(req)
        join, _ = music_bot._plays.cold_join(
            req,
            joiner=lambda: mock_ctx.invoke(music_bot.join),
            tracked=music_bot._restore_tasks,
        )
        return join

    async def test_a_request_arriving_mid_handshake_joins_the_cold_path(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """discord.py registers the voice client BEFORE the handshake completes, so
        for most of a join an arriving request sees one. Read as warm it takes no
        gate hold and is invisible to _abandon_cold_start's census, and a creator
        whose resolve then fails tears the player down under it."""
        join_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        songs = iter([song(1, mock_ctx), song(2, mock_ctx)])
        play_pipeline.queue_source = AsyncMock(
            side_effect=lambda *_a, **_k: next(songs)
        )

        with no_typing("src.commands.play.background_typing"):
            first = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="s1")
            )
            await settle()
            # Mid-handshake: the client exists, the join has not finished.
            mock_ctx.voice_client = connected_vc(mock_ctx)
            second = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="s2")
            )
            await settle()
            assert mp.playback_holds == 2, "the second request took no gate hold"
            join_gate.set()
            await asyncio.gather(first, second)

        mock_ctx.invoke.assert_awaited_once()  # still one join

    async def test_a_request_that_only_waited_reports_the_failed_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The P0: join() reports into the creator's context, so a request that
        merely awaited that join used to return None and say nothing at all."""
        join_gate = asyncio.Event()
        with no_typing("src.commands.play.background_typing"):
            mp, tasks = await self._two_cold_starts_onto_a_failed_join(
                music_bot, mock_ctx, join_gate
            )
            join_gate.set()
            await asyncio.gather(*tasks)

        mp.queue_put_front.assert_not_awaited()
        said = [
            call.kwargs["embed"].description
            for call in mock_ctx.send.await_args_list
            if call.kwargs.get("embed") is not None
        ]
        told = [text for text in said if "Couldn't join the voice channel" in text]
        # Exactly one: the waiter speaks for itself, the creator does not repeat
        # what join() already said in this channel.
        assert len(told) == 1, said
        assert "s2" in told[0]  # and it names the song that was dropped

    async def test_a_stop_during_the_join_is_reported_not_swallowed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """cleanup() cancels the guild's cold join. The waiting -play used to get
        that CancelledError out of its join wait, past every handler, into
        discord.py's dispatcher, which drops it: the author heard nothing."""
        join_gate = asyncio.Event()  # never set: a handshake still in flight
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        with no_typing("src.commands.play.background_typing"):
            play = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="s1")
            )
            await settle()
            # What -stop does: stamp the resolving requests, then cleanup's cancel.
            key = play_key(mock_ctx)
            music_bot._plays.inflight(key, "stop")
            await music_bot._plays.cancel_join(key)
            await play

        assert not play.cancelled()
        mp.queue_put_front.assert_not_awaited()
        said = [
            call.kwargs["embed"].description
            for call in mock_ctx.send.await_args_list
            if call.kwargs.get("embed") is not None
        ]
        dropped = [
            text for text in said if "`-stop` ran while it was resolving" in text
        ]
        assert len(dropped) == 1, said
        assert "s1" in dropped[0]

    async def test_a_cancelled_play_still_stops_at_its_join_wait(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The other half of the same handler: a cancellation aimed at the command
        itself is not a teardown's, and must not be reported as a drop."""
        join_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        with no_typing("src.commands.play.background_typing"):
            play = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="s1")
            )
            await settle()
            play.cancel()
            with pytest.raises(asyncio.CancelledError):
                await play
            join_gate.set()
            await settle()

        mp.queue_put_front.assert_not_awaited()
        for call_ in mock_ctx.send.await_args_list:
            embed = call_.kwargs.get("embed")
            assert embed is None or "ran while it was resolving" not in (
                embed.description or ""
            )

    async def test_a_failed_join_names_itself_on_the_span(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """join() swallows its own error, so without this the drop leaves no
        trace at all: no status, no attribute, no resolve_secs."""
        join_gate = asyncio.Event()
        with no_typing("src.commands.play.background_typing"), recording_span() as span:
            _, tasks = await self._two_cold_starts_onto_a_failed_join(
                music_bot, mock_ctx, join_gate
            )
            join_gate.set()
            await asyncio.gather(*tasks)

        assert ("play.dropped_by", "join_failed") in [
            recorded.args for recorded in span.set_attribute.call_args_list
        ]

    async def test_a_join_that_lands_reports_nothing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The notice rides the failure, not the wait: a shared join that works
        leaves both requests on the ordinary confirmation path."""
        join_gate = asyncio.Event()
        with no_typing("src.commands.play.background_typing"):
            mp, tasks = await self._two_cold_starts(music_bot, mock_ctx, join_gate)
            join_gate.set()
            await asyncio.gather(*tasks)

        assert mp.queue_put_front.await_count == 2
        for call_ in mock_ctx.send.await_args_list:
            embed = call_.kwargs.get("embed")
            if embed is not None:
                assert "Couldn't join the voice channel" not in (
                    embed.description or ""
                )

    async def test_a_stall_records_itself_on_the_span_and_the_log(
        self, music_bot: MusicBot, mock_ctx: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_PlaceStalled becomes a notice at both catch sites, so it never reaches
        _command_error's log-and-record: without this the failure most likely to be
        systemic — a Redis that accepts and stalls — leaves no operator signal."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.queue_put = AsyncMock(side_effect=_stalled_put)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            recording_span() as span,
            patch("src.play_placement.PLACE_TIMEOUT_SECS", 0.01),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        recorded = [call.args for call in span.set_attribute.call_args_list]
        assert ("play.verdict", "stalled") in recorded
        # Set inside the lock on every other path, so a request that never
        # acquired it would otherwise report no wait at all.
        assert any(name == "play.place_wait_secs" for name, _ in recorded)
        span.record_exception.assert_called()
        assert any("Place stalled" in r.message for r in caplog.records)

    @pytest.mark.parametrize("in_voice, wire", [(True, "place"), (False, "voice")])
    async def test_the_span_names_the_verdict_even_when_no_command_dropped_it(
        self, music_bot: MusicBot, mock_ctx: MagicMock, in_voice: bool, wire: str
    ) -> None:
        """dropped_by names a COMMAND; a voice refusal has none, so without a
        verdict attribute it is indistinguishable from a successful place."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        if not in_voice:
            mock_ctx.author.voice = None

        with no_typing("src.commands.play.background_typing"), recording_span() as span:
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        assert ("play.verdict", wire) in [
            call.args for call in span.set_attribute.call_args_list
        ]

    async def test_a_dropped_request_names_the_song_it_lost(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Three resolving requests get three of these; identical text leaves the
        author unable to tell which one died."""
        mp = mock_mp()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        gate = asyncio.Event()

        async def _slow(*_a: Any, **_k: Any) -> QueueObject:
            await gate.wait()
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_slow)
        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(
                    music_bot, mock_ctx, url="never gonna give you up"
                )
            )
            await settle()
            mp.retired = True  # -stop, a kick, the alone-watchdog
            gate.set()
            await task

        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "the session ended" in text
        assert "never gonna give you up" in text

    @pytest.mark.parametrize("cancelled", [0, 1], ids=["creator", "participant"])
    async def test_a_participant_cannot_cancel_the_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock, cancelled: int
    ) -> None:
        join_gate = asyncio.Event()
        play_cmd.abandon_cold_start = AsyncMock()
        with no_typing("src.commands.play.background_typing"):
            mp, tasks = await self._two_cold_starts(music_bot, mock_ctx, join_gate)
            tasks[cancelled].cancel()
            await settle()
            join = music_bot._plays._guilds[play_key(mock_ctx)].join
            assert join is not None and not join.cancelled()
            join_gate.set()
            await tasks[1 - cancelled]

        assert tasks[cancelled].cancelled()
        assert mp.queue_put_front.await_count == 1  # the survivor placed

    async def test_alone_a_failed_resolve_cancels_its_own_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The single-request rule is unchanged: nobody else waits on the join,
        and a teardown under a still-connecting join leaves join() to rebuild
        the player it then finds missing."""
        join_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        play_pipeline.queue_source = AsyncMock(side_effect=RuntimeError("no such song"))
        play_cmd.abandon_cold_start = AsyncMock()
        music_bot._command_error = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            await settle()

        play_cmd.abandon_cold_start.assert_awaited_once()
        assert not music_bot._plays._guilds  # the cancelled join cleared its slot
        assert mp.playback_holds == 0

    async def test_a_failed_resolve_leaves_a_shared_join_running(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The creator's resolve fails while a participant waits on the join it
        created: the join is the participant's now, and so is the teardown."""
        join_gate = asyncio.Event()
        fail_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)

        async def _resolve(_ctx: Any, _source: Any, **kw: Any) -> QueueObject:
            if kw["origin"] == "bad":
                await fail_gate.wait()
                raise RuntimeError("no such song")
            return song(2, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_resolve)
        music_bot._command_error = AsyncMock()
        music_bot.cleanup = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            creator = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="bad")
            )
            await settle()
            participant = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="good")
            )
            await settle()
            assert mp.playback_holds == 2
            fail_gate.set()
            await creator
            join = music_bot._plays._guilds[play_key(mock_ctx)].join
            assert join is not None and not join.cancelling()
            join_gate.set()
            await participant

        music_bot.cleanup.assert_not_awaited()
        mp.queue_put_front.assert_awaited_once()
        assert mp.playback_holds == 0

    async def test_a_join_being_cancelled_is_not_handed_to_the_next_request(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A creator that fails alone cancels its join, which settles a tick
        later. A request arriving in that tick gets a fresh join, not one about
        to raise at it."""
        join_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        outcomes = iter([RuntimeError("no such song"), song(2, mock_ctx)])

        async def _resolve(*_a: Any, **_k: Any) -> QueueObject:
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        play_pipeline.queue_source = AsyncMock(side_effect=_resolve)
        music_bot._command_error = AsyncMock()
        music_bot.cleanup = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            tasks = [
                asyncio.create_task(
                    command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
                )
                for n in (1, 2)
            ]
            await settle()
            # call_count: the dying join never ran, so it was never awaited.
            assert mock_ctx.invoke.call_count == 2  # a second join, not the dying one
            join_gate.set()
            await asyncio.gather(*tasks)

        mp.queue_put_front.assert_awaited_once()
        assert mp.playback_holds == 0

    async def test_a_failed_join_is_torn_down_exactly_once(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Last one out: the first failure sees the other's hold and skips, the
        second sees none and tears down."""
        join_gate = asyncio.Event()
        mp = self._cold(music_bot, mock_ctx, join_gate=join_gate)
        songs = iter([song(1, mock_ctx), song(2, mock_ctx)])
        play_pipeline.queue_source = AsyncMock(
            side_effect=lambda *_a, **_k: next(songs)
        )
        music_bot.cleanup = AsyncMock()

        async def _failed_join(*_a: Any, **_k: Any) -> None:
            await join_gate.wait()  # voice_client stays None: no usable client

        mock_ctx.invoke = AsyncMock(side_effect=_failed_join)

        with no_typing("src.commands.play.background_typing"):
            tasks = [
                asyncio.create_task(
                    command_callback(MusicBot.play)(music_bot, mock_ctx, url=f"s{n}")
                )
                for n in (1, 2)
            ]
            await settle()
            join_gate.set()
            await asyncio.gather(*tasks)

        music_bot.cleanup.assert_awaited_once()
        mp.queue_put_front.assert_not_awaited()

    def test_teardown_decision_and_hold_release_have_no_await_between_them(
        self,
    ) -> None:
        """_abandon_cold_start's skip reads the other participant's hold, and the
        hold is released by leaving the stack. An await between the two — a
        notice, a log flush — lets both participants skip."""
        import inspect

        lines = inspect.getsource(play_cmd._resolve_and_place).splitlines()
        decisions = [
            i for i, line in enumerate(lines) if "await abandon_cold_start(" in line
        ]
        assert decisions, "the cold-start block moved; re-anchor this test"
        for i in decisions:
            following = next(
                line.strip()
                for line in lines[i + 1 :]
                if line.strip() and not line.strip().startswith("#")
            )
            assert following.startswith(("return", "raise")), (i, following)
        # And the decision itself: _abandon_cold_start reads the OTHER
        # participant's hold and returns on it. An await between those two lets
        # that participant reach its own decision while this hold is still
        # counted, and then both skip and nobody tears the player down.
        guard = inspect.getsource(abandon_cold_start).splitlines()
        read = next(n for n, line in enumerate(guard) if "playback_holds > 1" in line)
        assert guard[read + 1].strip().startswith("return"), guard[read + 1]


class TestPlacementRevalidationCarriesDispatch:
    """place() re-runs the voice check after the resolve, on the dispatch-time
    reading of what this -play is."""

    async def test_a_pause_during_the_resolve_does_not_refuse_a_plain_play(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A plain -play from another channel is exempt from the same-channel rule —
        appending costs the listeners there nothing. Re-deriving queue_control under
        the lock reads a pause that landed during the resolve and refuses an append
        that takes nothing from anyone."""
        vc = playing_vc(mock_ctx)
        vc.is_paused = MagicMock(return_value=False)
        vc.channel = MagicMock()  # the author is somewhere else
        mock_ctx.voice_client = vc
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)

        async def _pause_mid_resolve(*_a: Any, **_kw: Any) -> QueueObject:
            vc.is_paused.return_value = True
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_pause_mid_resolve)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put.assert_awaited()

    async def test_a_now_is_still_gated_on_the_same_channel(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The carried value must not become a blanket exemption: --now is queue
        control at dispatch and stays gated."""
        vc = playing_vc(mock_ctx)
        vc.is_paused = MagicMock(return_value=False)
        vc.channel = MagicMock()
        mock_ctx.voice_client = vc
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--next test"
            )

        mp.queue_put_next.assert_not_awaited()


class TestTheInterjectionHeadMustBePlayable:
    """This flow stops what is already playing, so the head has to be known
    playable first — and a ytdl:source entry written by an earlier flat resolve
    carries no stream URL, so a FULL resolve can reach here having proved nothing."""

    @pytest.fixture
    def live_mp(self) -> MagicMock:
        from src.musicplayer import InterjectOutcome

        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=False,
                returns_paused=False,
            )
        )
        return mp

    @pytest.fixture
    def live_vc(self, mock_ctx: MagicMock) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        return in_authors_channel(vc, mock_ctx)

    async def test_an_unwarmable_head_does_not_stop_the_song(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=AsyncMock(return_value=None)),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        live_mp.interject.assert_not_awaited()
        live_vc.stop.assert_not_called()
        text = mock_ctx.send.await_args.kwargs["embed"].description
        assert "left alone" in text

    async def test_a_warmed_head_interjects(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The gate must not refuse the ordinary case."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
            )
        )

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=passthrough_prefetch()),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="--now test")

        live_mp.interject.assert_awaited()


class TestAQuotedRequestIsDroppable:
    """-remove matches the origin the queue entry carries, which _play unquotes."""

    async def test_a_quoted_in_flight_request_carries_the_unquoted_query(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = mock_mp()
        mock_ctx.voice_client = playing_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mp)
        gate = asyncio.Event()
        play_pipeline.queue_source = _gated_resolve(song(1, mock_ctx), gate)

        with no_typing("src.commands.play.background_typing"):
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url='"some song"')
            )
            await settle()
            inflight = music_bot._plays._guilds[play_key(mock_ctx)].inflight
            assert [r.query for r in inflight] == ["some song"]
            gate.set()
            await task


class TestTheGateHoldEndsAtTheInsert:
    """defer_playback keeps a Redis-restored head from starting before this request's
    put_front lands. The put is what satisfies it; the confirmation is not."""

    @staticmethod
    def _cold(music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)
        return mp

    async def test_the_hold_is_gone_before_the_confirmation_is_sent(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """An embed send plus a reaction is one or two Discord round trips, and they
        used to sit between the front insert and the first note."""
        mp = self._cold(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        replying = asyncio.Event()
        holds_at_reply: list[int] = []

        async def _slow_reply(*_a: Any, **_k: Any) -> None:
            holds_at_reply.append(mp.playback_holds)
            replying.set()
            await asyncio.sleep(0)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_pipeline._reply", new=_slow_reply),
        ):
            play = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            )
            await settle()
            await play

        mp.queue_put_front.assert_awaited_once()
        assert replying.is_set()
        assert holds_at_reply == [0]  # released at the put, not at the reply

    async def test_a_playlist_releases_before_its_reply_and_warm(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._cold(music_bot, mock_ctx)
        tracks = [song(1, mock_ctx), song(2, mock_ctx)]
        play_pipeline.queue_source = AsyncMock(
            return_value=ResolvedPlaylist(tracks=tracks, skipped=0)
        )
        play_pipeline._warm_front_track = AsyncMock()
        holds_at_reply: list[int] = []

        async def _slow_reply(*_a: Any, **_k: Any) -> None:
            holds_at_reply.append(mp.playback_holds)

        source = YTSource(
            url="https://www.youtube.com/playlist?list=PLx",
            process=False,
            type=SourceType.PLAYLIST,
            collection_id="PLx",
        )
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_pipeline._reply", new=_slow_reply),
            patch(
                "src.commands.play.resolve_input", new=AsyncMock(return_value=source)
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="https://www.youtube.com/playlist?list=PLx"
            )

        mp.queue_put_front.assert_awaited_once()
        assert holds_at_reply == [0]

    async def test_a_request_that_does_not_place_still_releases(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The early release is idempotent, so the stack that owns the hold is still
        what covers every exit that never reached a put."""
        mp = self._cold(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        play_cmd.abandon_cold_start = AsyncMock()
        mp.wait_for_restore = AsyncMock(return_value=False)

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")

        mp.queue_put_front.assert_not_awaited()
        assert mp.playback_holds == 0


class TestTheJoinAcknowledgementIsSpawned:
    """-join's 👋 and latency line are two Discord round trips after the handshake.
    Every cold-start -play awaits the whole join task before it may place."""

    async def test_a_cold_start_places_while_the_greeting_is_still_sending(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        mp = _holding_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._restore_tasks = set()
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        mp.store = None  # join() persists the channel pair only when there is one
        sending = asyncio.Event()

        async def _slow_reaction(emoji: str) -> None:
            # Only the greeting stalls; the confirmation's own 👍 must still land,
            # or this asserts nothing about which of the two the place waited on.
            if emoji != "👋":
                return
            sending.set()
            await asyncio.Event().wait()  # never completes

        mock_ctx.message.add_reaction = AsyncMock(side_effect=_slow_reaction)

        async def _join(*_a: Any, **_k: Any) -> None:
            mock_ctx.voice_client = connected_vc(mock_ctx)
            await command_callback(MusicBot.join)(music_bot, mock_ctx)

        mock_ctx.invoke = AsyncMock(side_effect=_join)

        with no_typing("src.commands.play.background_typing"):
            play = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url="a")
            )
            await settle()
            assert sending.is_set()  # the greeting really did start
            # Bounded: awaited rather than spawned, the greeting never returns and
            # this would hang out the suite deadline instead of failing.
            async with asyncio.timeout(5):
                await play

        mp.queue_put_front.assert_awaited_once()  # and the song landed anyway


class TestPlaynowWrapper:
    """`-playnow` is `-play --now` under another name. It survives as a spelling
    users already know; it must not become a second implementation, so every row
    asserts the flag route's own seams were driven."""

    @staticmethod
    def _vc(*, playing: bool = False, paused: bool = False) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = playing
        vc.is_paused.return_value = paused
        vc.is_connected.return_value = True
        return vc

    def _wire(
        self, music_bot: MusicBot, mock_ctx: MagicMock, *, live: bool
    ) -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock() if live else None
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        play_pipeline.interject_flow = AsyncMock()
        play_cmd.abandon_cold_start = AsyncMock()
        music_bot._command_error = AsyncMock()
        mock_ctx.invoke = AsyncMock()
        seams = MagicMock()
        seams.mp = mp
        seams.queue_source = play_pipeline.queue_source
        seams.enqueue_single = play_pipeline.enqueue_single
        seams.interject = play_pipeline.interject_flow
        seams.command_error = music_bot._command_error
        return seams

    async def test_it_interjects_a_live_song(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnow)(music_bot, mock_ctx, url="s")
        seams.interject.assert_awaited_once()
        seams.command_error.assert_not_awaited()

    async def test_with_nothing_playing_it_enqueues_like_play(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The fall-through the old command had, now inherited from the flag route:
        `--now` with nothing to interrupt places rather than failing."""
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = self._vc()
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnow)(music_bot, mock_ctx, url="s")
        seams.interject.assert_not_awaited()
        seams.enqueue_single.assert_awaited_once()
        seams.command_error.assert_not_awaited()

    async def test_the_flag_never_reaches_the_query(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The origin is what -remove matches on. A prepended flag left in it would
        persist a user_input the user never typed."""
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = self._vc()
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnow)(
                music_bot, mock_ctx, url="never gonna give you up"
            )
        assert (
            seams.queue_source.await_args.kwargs["origin"] == "never gonna give you up"
        )

    async def test_a_flag_typed_anyway_is_not_searched_for(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-playnow --next x` is still now. Prepending alone would leave `--next`
        in the query and search for it as text."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnow)(
                music_bot, mock_ctx, url="--next some song"
            )
        seams.interject.assert_awaited_once()
        assert "--next" not in seams.interject.await_args.args[1]

    def test_it_is_registered_and_listed(self, music_bot: MusicBot) -> None:
        cmd = music_bot.playnow
        assert cmd.name == "playnow" and "pn" in cmd.aliases
        assert "playnow" in CATEGORY_COMMANDS["Playback"]


class TestPlaynextWrapper:
    """`-playnext` is `-play --next` under another name, the `--now` wrapper's twin.
    It front-inserts without interrupting, so unlike `-playnow` a live song keeps
    playing and nothing is parked."""

    @staticmethod
    def _vc(*, playing: bool = False) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = playing
        vc.is_paused.return_value = False
        vc.is_connected.return_value = True
        return vc

    def _wire(
        self, music_bot: MusicBot, mock_ctx: MagicMock, *, live: bool
    ) -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock() if live else None
        music_bot.get_mp = MagicMock(return_value=mp)
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        play_pipeline.interject_flow = AsyncMock()
        music_bot._command_error = AsyncMock()
        mock_ctx.invoke = AsyncMock()
        seams = MagicMock()
        seams.mp = mp
        seams.queue_source = play_pipeline.queue_source
        seams.enqueue_single = play_pipeline.enqueue_single
        seams.interject = play_pipeline.interject_flow
        seams.command_error = music_bot._command_error
        return seams

    async def test_it_front_inserts_without_interrupting(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The whole difference from -playnow: a live song is left alone."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnext)(music_bot, mock_ctx, url="s")
        seams.interject.assert_not_awaited()
        seams.enqueue_single.assert_awaited_once()
        assert seams.enqueue_single.await_args.kwargs["placement"] is Placement.NEXT
        seams.command_error.assert_not_awaited()

    async def test_the_flag_never_reaches_the_query(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnext)(
                music_bot, mock_ctx, url="never gonna give you up"
            )
        assert (
            seams.queue_source.await_args.kwargs["origin"] == "never gonna give you up"
        )

    async def test_a_flag_typed_anyway_is_not_searched_for(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-playnext --now x` is still next: the placement this command names wins,
        and the flag does not survive into the query as text."""
        seams = self._wire(music_bot, mock_ctx, live=True)
        mock_ctx.voice_client = self._vc(playing=True)
        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.playnext)(
                music_bot, mock_ctx, url="--now some song"
            )
        seams.interject.assert_not_awaited()
        assert seams.queue_source.await_args.kwargs["origin"] == "some song"

    def test_it_is_registered_and_listed(self, music_bot: MusicBot) -> None:
        cmd = music_bot.playnext
        assert cmd.name == "playnext" and "pnx" in cmd.aliases
        assert "playnext" in CATEGORY_COMMANDS["Playback"]


class TestResolveWaitExpiredReply:
    """The new error a user actually hits under a saturated pool. Its reply had
    zero coverage: commands/play.py regressed off 100% on exactly these lines."""

    _PLAYLIST = "https://www.youtube.com/playlist?list=PLwaittest"

    async def test_an_expired_slot_wait_tells_the_channel(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Nothing was searched and nothing was queued, so "try again" here is
        honest in a way it is not for a stalled place."""
        with (
            no_typing("src.commands.play.background_typing"),
            patch(
                "src.play_pipeline.queue_source",
                new=AsyncMock(side_effect=ResolveWaitExpired(120.0)),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="https://yt.com/v=1"
            )

        said = " ".join(
            str(c.kwargs.get("embed").description)
            for c in mock_ctx.send.call_args_list
            if c.kwargs.get("embed") is not None
        )
        assert "too many songs being looked up" in said
        # The class name is what it says without a handler.
        assert "ResolveWaitExpired" not in said

    async def test_the_interject_branch_reports_it_too(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
    ) -> None:
        """The interject route has its own handler, because _resolve_and_place's
        unwinds a join and would name the wrong subsystem."""
        from src.musicplayer import InterjectOutcome

        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original", resume_position=1, was_paused=False
            )
        )
        music_bot.get_mp = MagicMock(return_value=mp)
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        vc.channel = mock_ctx.author.voice.channel
        mock_ctx.voice_client = vc

        with (
            no_typing("src.commands.play.background_typing"),
            patch(
                "src.play_pipeline._resolve_interjection_source",
                new=AsyncMock(side_effect=ResolveWaitExpired(120.0)),
            ),
        ):
            # --now: a plain -play over a PLAYING song does not interject.
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--now https://yt.com/v=1"
            )

        said = " ".join(
            str(c.kwargs.get("embed").description)
            for c in mock_ctx.send.call_args_list
            if c.kwargs.get("embed") is not None
        )
        assert "too many songs being looked up" in said
        assert "ResolveWaitExpired" not in said


@contextlib.asynccontextmanager
async def _recording_hold(order: list[str], label: str) -> AsyncIterator[None]:
    """A defer_playback stand-in that records when its hold is released."""
    try:
        yield
    finally:
        order.append(label)


class _CardSpy:
    """A stand-in for enqueue_progress that counts entries and exits and yields a
    real handle, so a caller's `progress.update` is exercised rather than stubbed.

    Records kwargs as well as args. Everything the card is TOLD arrives by
    keyword — the placement note, the debug footer — so a spy that kept only
    positional arguments observed the two it could never be passed, and every
    one of them could be mutated to "" with the whole suite green."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.handle = EnqueueProgress()
        self.entered = 0
        self.exited = 0

    @property
    def last_kwargs(self) -> dict[str, Any]:
        return self.kwargs[-1]

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(args)
        self.kwargs.append(kwargs)
        return self._card()

    @contextlib.asynccontextmanager
    async def _card(self) -> AsyncIterator[EnqueueProgress]:
        self.entered += 1
        try:
            yield self.handle
        finally:
            self.exited += 1


class TestQueueProgressCard:
    """The card is armed for collections only, on both entry points, and taken
    back on every exit. What it renders is tests/test_queue_progress.py's."""

    _PLAYLIST = "https://www.youtube.com/playlist?list=PLcardtest"

    @pytest.fixture
    def live_mp(self) -> MagicMock:
        from src.musicplayer import InterjectOutcome

        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=False,
            )
        )
        return mp

    @pytest.fixture
    def live_vc(self, mock_ctx: MagicMock) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        return in_authors_channel(vc, mock_ctx)

    def _warm(self, music_bot: MusicBot, mock_ctx: MagicMock) -> MagicMock:
        mock_ctx.voice_client = playing_vc(mock_ctx)
        mp = mock_mp()
        music_bot.get_mp = MagicMock(return_value=mp)
        return mp

    async def _play(
        self, music_bot: MusicBot, mock_ctx: MagicMock, url: str, card: _CardSpy
    ) -> MagicMock:
        """Run -play with the card and the notice both spied. Returns the notice
        spy: which of the two armed is the assertion in half these tests."""
        notice = MagicMock(return_value=contextlib.nullcontext())
        mock_ctx.message.content = f"-play {url}"
        with (
            no_typing("src.commands.play.background_typing"),
            patch("src.commands.play.slow_resolve_notice", new=notice),
            patch("src.commands.play.enqueue_progress", new=card),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)
        return notice

    async def test_the_card_is_taken_back_after_the_gate_hold_releases(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The behaviour the source check below stands for. LIFO: the card is
        entered before the hold, so it unwinds after — taking it back awaits a
        Discord call, and on a cold start no await may sit between
        _abandon_cold_start's hold-count read and the hold's release."""
        order: list[str] = []
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]

        mp = mock_mp()
        mp.defer_playback = MagicMock(
            return_value=_recording_hold(order, "hold released")
        )
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.voice_client = None

        class _OrderedCard(_CardSpy):
            @contextlib.asynccontextmanager
            async def _card(self) -> AsyncIterator[EnqueueProgress]:
                self.entered += 1
                order.append("card entered")
                try:
                    yield self.handle
                finally:
                    self.exited += 1
                    order.append("card retracted")

        card = _OrderedCard()
        with patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert order.index("card entered") < order.index("hold released")
        assert order.index("hold released") < order.index("card retracted")

    def test_the_card_is_entered_before_the_gate_hold(self) -> None:
        """LIFO: taking the card back awaits a Discord call, and on a cold start
        that await may not sit between the teardown decision and the hold release.
        The existing source-inspection test cannot see this — the await lands
        inside AsyncExitStack.__aexit__, not on a line of _resolve_and_place."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(play_cmd._resolve_and_place).strip())
        entries = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "enter_async_context"
        ]
        cards = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "enqueue_progress"
        ]
        holds = [
            node.value.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Await)
            and any(isinstance(t, ast.Name) and t.id == "hold" for t in node.targets)
        ]
        assert cards and holds and entries
        assert max(cards) < min(holds), (cards, holds)

    async def test_the_card_is_told_where_the_playlist_will_land(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The note is the card's only statement of placement. Passed by keyword,
        so a spy that kept only positional arguments could never see it — and it
        could be mutated to "" with the whole suite green."""
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        notes: dict[str, str] = {}
        for flag in ("", "--next"):
            card = _CardSpy()
            with patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)):
                await self._play(
                    music_bot, mock_ctx, f"{flag} {self._PLAYLIST}".strip(), card
                )
            notes[flag] = card.last_kwargs["placement_note"]

        # Nothing to say for a tail insert: the confirmation already says it.
        assert notes[""] == ""
        assert "next" in notes["--next"]

    async def test_an_interjecting_card_says_it_will_interrupt(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The other note, and the only branch that can produce it: over a live
        song a playlist stops what is playing, which is not what the queue-tail
        wording says."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=stub_yt_playlist([first]),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )

        assert "nterrupt" in card.last_kwargs["placement_note"]

    async def test_each_entry_point_hands_the_card_its_servers_delay(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """Read from the cache as the card is entered, at both places a playlist
        can enter one: a plain -play and an interjection over a live song."""
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )
        self._warm(music_bot, mock_ctx)
        card = _CardSpy()
        with patch.object(YTDL, "yt_playlist", new=AsyncMock(return_value=[first])):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)
        assert card.last_kwargs["delay"] == 2.5

        await music_bot.guild_settings.write(
            mock_ctx.guild.id, GuildConfig(queue_progress_delay_secs=45.0)
        )
        card = _CardSpy()
        with patch.object(YTDL, "yt_playlist", new=AsyncMock(return_value=[first])):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)
        assert card.last_kwargs["delay"] == 45.0

        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=AsyncMock(return_value=[first]),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )
        assert card.last_kwargs["delay"] == 45.0

    @pytest.mark.parametrize("cold", [False, True], ids=["warm", "cold"])
    async def test_the_cards_handle_reaches_the_extraction(
        self, music_bot: MusicBot, mock_ctx: MagicMock, cold: bool
    ) -> None:
        """The seam phase 3 hangs off. on_progress=None anywhere between the card
        and yt_playlist leaves every YouTube bar indeterminate forever, with the
        playlist still queueing and nothing failing. The cold start passes it at
        its own call site, and the first -play <playlist> of a session is cold."""
        if cold:
            music_bot.get_mp = MagicMock(return_value=mock_mp())
            mock_ctx.voice_client = None

            async def _join(*_: Any) -> None:
                mock_ctx.voice_client = connected_vc(mock_ctx)

            mock_ctx.invoke = AsyncMock(side_effect=_join)
        else:
            self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()
        playlist = stub_yt_playlist(tracks)

        with patch.object(YTDL, "yt_playlist", new=playlist):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert (awaited := playlist.await_args) is not None
        reporter = awaited.kwargs["on_progress"]
        assert reporter is not None
        # The handle the card yielded, not some other callable: reporting into a
        # different EnqueueProgress moves a bar nobody is looking at.
        reporter(4, 9)
        assert (card.handle.done, card.handle.total) == (4, 9)

    async def test_a_single_track_interjection_gets_the_notice(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The other half of the same `if`. A single track over a live song took
        the same 1-4s resolve and said nothing at all, because this entry point
        only ever armed the card. It waits the server's slow-notice, like -play's."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        await music_bot.guild_settings.write(
            mock_ctx.guild.id, GuildConfig(slow_notice_secs=20.0)
        )
        notice = MagicMock(return_value=contextlib.nullcontext())
        card = _CardSpy()
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )

        with (
            patch("src.play_pipeline.slow_resolve_notice", new=notice),
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch("src.play_pipeline.YTDL.yt_source", new=AsyncMock(return_value=qobj)),
            patch(
                "src.play_pipeline.YTDL.prefetch_stream",
                new=passthrough_prefetch(),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--now https://yt.com/v=1"
            )

        notice.assert_called_once()
        assert notice.call_args.kwargs["delay"] == 20.0
        assert card.entered == 0

    async def test_the_interjection_card_outlives_the_interrupt(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The retraction is a Discord round trip, and this is the one command
        whose point is stopping what is playing promptly — so it lands after
        interject(), not between the resolve and the interrupt."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        order: list[str] = []
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )

        class _OrderedCard(_CardSpy):
            @contextlib.asynccontextmanager
            async def _card(self) -> AsyncIterator[EnqueueProgress]:
                self.entered += 1
                try:
                    yield self.handle
                finally:
                    self.exited += 1
                    order.append("card retracted")

        async def _interject(*_a: Any, **_k: Any) -> Any:
            from src.musicplayer import InterjectOutcome

            order.append("interrupted")
            return InterjectOutcome(
                interrupted_title="Original", resume_position=1, was_paused=False
            )

        live_mp.interject = AsyncMock(side_effect=_interject)
        card = _OrderedCard()

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=stub_yt_playlist([first]),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )

        assert order == ["interrupted", "card retracted"]

    async def test_a_reply_slower_than_the_delay_brings_no_card_up(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The real card, not the spy. A playlist queued inside the delay whose
        reply then outlasted it — on a cold start Discord held the reaction for
        2.0s — put its card up under the confirmation it should never share a
        channel with."""
        self._warm(music_bot, mock_ctx)
        message = MagicMock(spec=discord.Message)
        message.edit = AsyncMock()
        message.delete = AsyncMock()
        mock_ctx.channel.send = AsyncMock(return_value=message)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]

        async def _slow_reply(*_: Any, **__: Any) -> None:
            await asyncio.sleep(0.2)

        mock_ctx.message.content = f"-play {self._PLAYLIST}"
        config.queue_progress_delay_secs.set_override(0.05)
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.play_pipeline._reply", new=AsyncMock(side_effect=_slow_reply)),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=self._PLAYLIST
            )

        mock_ctx.channel.send.assert_not_awaited()

    async def test_the_card_settles_before_the_confirmation_is_sent(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()
        seen: list[bool] = []

        async def _reply(*_: Any, **__: Any) -> None:
            seen.append(card.last_kwargs["request_settled"].is_set())

        with (
            patch("src.play_pipeline._reply", new=AsyncMock(side_effect=_reply)),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert seen == [True]

    async def test_the_notice_settles_before_the_confirmation_is_sent(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The same `if`, the other message: a song found just inside the notice's
        delay has the same reply after it."""
        self._warm(music_bot, mock_ctx)
        notice = MagicMock(return_value=contextlib.nullcontext())
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )
        seen: list[bool] = []

        async def _reply(*_: Any, **__: Any) -> None:
            seen.append(notice.call_args.kwargs["request_settled"].is_set())

        mock_ctx.message.content = "-play https://yt.com/v=1"
        with (
            no_typing("src.commands.play.background_typing"),
            patch("src.commands.play.slow_resolve_notice", new=notice),
            patch("src.play_pipeline._reply", new=AsyncMock(side_effect=_reply)),
            patch.object(YTDL, "yt_source", new=AsyncMock(return_value=qobj)),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="https://yt.com/v=1"
            )

        assert seen == [True]

    async def test_the_interjection_card_settles_between_the_interrupt_and_the_reply(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The second entry point. Still after interject(), which is the point of
        this command, and no longer after the reply."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )
        seen: dict[str, bool] = {}

        async def _interject(*_a: Any, **_k: Any) -> Any:
            from src.musicplayer import InterjectOutcome

            seen["interrupt"] = card.last_kwargs["request_settled"].is_set()
            return InterjectOutcome(
                interrupted_title="Original", resume_position=1, was_paused=False
            )

        async def _send(*_a: Any, **_k: Any) -> None:
            seen["reply"] = card.last_kwargs["request_settled"].is_set()

        live_mp.interject = AsyncMock(side_effect=_interject)
        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch("src.play_pipeline.send_embed", new=AsyncMock(side_effect=_send)),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=stub_yt_playlist([first]),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )

        assert seen == {"interrupt": False, "reply": True}

    async def test_the_interjection_leg_reports_progress_too(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """A second yt_playlist call site, and the one a _resolve_and_place-shaped
        test cannot reach."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )
        playlist = stub_yt_playlist([first])

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch("src.play_pipeline.YTDL.yt_playlist", new=playlist),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )

        assert (awaited := playlist.await_args) is not None
        reporter = awaited.kwargs["on_progress"]
        assert reporter is not None
        reporter(2, 5)
        assert (card.handle.done, card.handle.total) == (2, 5)

    async def test_the_card_carries_the_debug_footer(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The card sends through ctx.channel.send, which bypasses the decoration
        MusicContext.send applies — so the footer has to be threaded in, and it is
        pre-rendered once because a per-tick-varying one would edit every tick."""
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()
        with (
            patch.object(MusicBot, "debug_suffix", return_value="trace=abc123"),
            patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)),
        ):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)
        assert card.last_kwargs["debug_suffix"] == "trace=abc123"

    async def test_the_card_is_told_which_source_it_is_about(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The source is what the card reads the playlist link off, and what
        decides a determinate bar from an elapsed line."""
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()
        with patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)
        assert card.calls[-1][1].playlist_url == self._PLAYLIST

    async def test_a_collection_gets_the_card_and_not_the_notice(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Two messages for one -play is worse than either alone."""
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()

        with patch.object(YTDL, "yt_playlist", new=stub_yt_playlist(tracks)):
            notice = await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert (card.entered, card.exited) == (1, 1)
        notice.assert_not_called()

    async def test_a_single_track_gets_the_notice_and_not_the_card(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        play_pipeline.queue_source = AsyncMock(return_value=song(1, mock_ctx))
        card = _CardSpy()

        notice = await self._play(music_bot, mock_ctx, "just a search", card)

        assert card.entered == 0
        notice.assert_called_once()

    async def test_the_card_is_taken_back_when_the_resolve_raises(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        card = _CardSpy()

        with patch.object(
            YTDL, "yt_playlist", new=AsyncMock(side_effect=Exception("yt-dlp failed"))
        ):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert (card.entered, card.exited) == (1, 1)

    async def test_the_card_is_taken_back_when_the_request_is_dropped(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """-clear during the resolve: place() refuses, _report_dropped replies,
        and the card still goes."""
        mp = self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()

        async def _dropped(*_: Any, **__: Any) -> YoutubePlaylist:
            mp.queue.generation += 1
            return YoutubePlaylist(title=None, tracks=tracks, unavailable=0)

        with patch.object(YTDL, "yt_playlist", new=AsyncMock(side_effect=_dropped)):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        mp.queue_put.assert_not_awaited()
        assert (card.entered, card.exited) == (1, 1)

    async def test_a_drop_stamped_mid_resolve_reaches_the_card(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """place() reads the stamp only once the resolve returns, so the card is
        handed the request's own signal to take itself back sooner."""
        self._warm(music_bot, mock_ctx)
        tracks = [
            QueueObject(
                webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
            )
        ]
        card = _CardSpy()

        async def _stopped(*_: Any, **__: Any) -> YoutubePlaylist:
            music_bot._plays.inflight(mock_ctx.guild.id, "stop")
            return YoutubePlaylist(title=None, tracks=tracks, unavailable=0)

        with patch.object(YTDL, "yt_playlist", new=AsyncMock(side_effect=_stopped)):
            await self._play(music_bot, mock_ctx, self._PLAYLIST, card)

        assert card.last_kwargs["request_settled"].is_set()

    async def test_a_drop_stamped_mid_resolve_reaches_the_notice(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)

        async def _stopped(*_: Any, **__: Any) -> QueueObject:
            music_bot._plays.inflight(mock_ctx.guild.id, "stop")
            return song(1, mock_ctx)

        play_pipeline.queue_source = AsyncMock(side_effect=_stopped)
        notice = await self._play(music_bot, mock_ctx, "just a search", _CardSpy())

        assert notice.call_args.kwargs["request_settled"].is_set()

    async def test_the_interjection_card_and_notice_hear_a_drop_too(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        notice = MagicMock(return_value=contextlib.nullcontext())
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )

        async def _stopped_playlist(*_: Any, **__: Any) -> YoutubePlaylist:
            music_bot._plays.inflight(mock_ctx.guild.id, "stop")
            return YoutubePlaylist(title=None, tracks=[first], unavailable=0)

        async def _stopped_track(*_: Any, **__: Any) -> QueueObject:
            music_bot._plays.inflight(mock_ctx.guild.id, "stop")
            return first

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch("src.play_pipeline.slow_resolve_notice", new=notice),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=AsyncMock(side_effect=_stopped_playlist),
            ),
            patch(
                "src.play_pipeline.YTDL.yt_source",
                new=AsyncMock(side_effect=_stopped_track),
            ),
            patch(
                "src.play_pipeline.YTDL.prefetch_stream",
                new=passthrough_prefetch(),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--now https://yt.com/v=1"
            )

        assert card.last_kwargs["request_settled"].is_set()
        assert notice.call_args.kwargs["request_settled"].is_set()

    async def test_the_card_is_taken_back_when_the_command_is_cancelled(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        self._warm(music_bot, mock_ctx)
        gate = asyncio.Event()
        card = _CardSpy()

        async def _hang(*_: Any, **__: Any) -> YoutubePlaylist:
            await gate.wait()
            return YoutubePlaylist(title=None, tracks=[], unavailable=0)

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch("src.commands.play.enqueue_progress", new=card),
            patch.object(YTDL, "yt_playlist", new=AsyncMock(side_effect=_hang)),
        ):
            mock_ctx.message.content = f"-play {self._PLAYLIST}"
            task = asyncio.create_task(
                command_callback(MusicBot.play)(music_bot, mock_ctx, url=self._PLAYLIST)
            )
            await settle()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert (card.entered, card.exited) == (1, 1)

    async def test_the_interjection_branch_gets_one_too(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """`-play --now <playlist>` never reaches _resolve_and_place, so a
        _resolve_and_place-shaped test cannot see this branch: it returns at
        commands/play.py's live_vc check, one level above. CLAUDE.md has --now
        take a playlist in full, which is the long-collection case."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()
        first = QueueObject(
            webpage_url="https://yt.com/v=1", title="One", requester=mock_ctx.author
        )

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_playlist",
                new=stub_yt_playlist([first]),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._PLAYLIST}"
            )

        live_mp.interject.assert_awaited_once()
        assert (card.entered, card.exited) == (1, 1)

    async def test_a_single_track_interjection_gets_no_card(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        card = _CardSpy()

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.queue_source",
                new=AsyncMock(return_value=song(1, mock_ctx)),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url="--now a search"
            )

        assert card.entered == 0

    async def test_the_collection_walk_reports_into_the_handle(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The seam that makes the bar move: queue_source hands the callback to
        Spotify's pager, and nothing between here and there may drop it."""
        self._warm(music_bot, mock_ctx)
        assert music_bot.spotify is not None
        seen: list[Any] = []

        async def _playlist(_pid: str, *, on_progress: Any = None) -> SpotifyPlaylist:
            seen.append(on_progress)
            if on_progress is not None:
                on_progress(100, 250)
            return SpotifyPlaylist(
                name=None,
                titles=["One"],
                duration_secs=0,
                duration_partial=False,
                unavailable=0,
            )

        music_bot.spotify.playlist = AsyncMock(side_effect=_playlist)
        card = _CardSpy()

        with patch.object(
            YTDL, "yt_source", new=AsyncMock(return_value=song(1, mock_ctx))
        ):
            await self._play(
                music_bot,
                mock_ctx,
                "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
                card,
            )

        assert seen and seen[0] is not None
        assert (card.handle.done, card.handle.total) == (100, 250)

    async def test_the_spotify_interjection_leg_reports_progress_too(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The Spotify branch of _resolve_interjection_source passes the callback at
        its own call site, which no _resolve_and_place-shaped test reaches."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        assert music_bot.spotify is not None

        async def _playlist(_pid: str, *, on_progress: Any = None) -> SpotifyPlaylist:
            if on_progress is not None:
                on_progress(100, 250)
            return SpotifyPlaylist(
                name=None,
                titles=["One", "Two"],
                duration_secs=0,
                duration_partial=False,
                unavailable=0,
            )

        music_bot.spotify.playlist = AsyncMock(side_effect=_playlist)
        card = _CardSpy()

        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_source",
                new=AsyncMock(return_value=song(1, mock_ctx)),
            ),
            patch(
                "src.play_pipeline.YTDL.prefetch_stream",
                new=passthrough_prefetch(),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot,
                mock_ctx,
                url="--now https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
            )

        assert card.entered == 1
        assert (card.handle.done, card.handle.total) == (100, 250)

    async def test_an_album_arms_the_card_and_confirms_an_album(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """is_collection and the pipeline's own check each list the collection
        types; an album missing from either gets the wrong message or none."""
        self._warm(music_bot, mock_ctx)
        assert music_bot.spotify is not None  # fixture provides a mock client

        async def _album(_aid: str, *, on_progress: Any = None) -> SpotifyPlaylist:
            if on_progress is not None:
                on_progress(7, 12)
            return _album_walk(["One", "Two"])

        music_bot.spotify.album = AsyncMock(side_effect=_album)
        card = _CardSpy()
        notice = await self._play(music_bot, mock_ctx, _ALBUM_LINK, card)

        assert card.entered == 1 and card.exited == 1
        assert (card.handle.done, card.handle.total) == (7, 12)
        notice.assert_not_called()
        titles = [
            e.title
            for call in mock_ctx.send.call_args_list
            for e in [call.kwargs.get("embed"), *(call.kwargs.get("embeds") or [])]
            if e is not None
        ]
        assert "Queued album — 2 songs" in titles, titles
        # The rows the card lists, end to end: mock_mp stubs queued_rows, so
        # without this the card's body was a MagicMock repr and nothing noticed.
        sent = _sent_descriptions(mock_ctx)
        assert any(MOCK_QUEUED_ROWS in d for d in sent), sent

    async def test_now_with_an_album_arms_the_card(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        mock_ctx.voice_client = live_vc
        assert music_bot.spotify is not None  # fixture provides a mock client
        music_bot.spotify.album = AsyncMock(return_value=_album_walk(["One", "Two"]))
        card = _CardSpy()
        with (
            patch("src.play_pipeline.enqueue_progress", new=card),
            patch(
                "src.play_pipeline.YTDL.yt_source",
                new=AsyncMock(return_value=song(1, mock_ctx)),
            ),
            patch(
                "src.play_pipeline.YTDL.prefetch_stream",
                new=passthrough_prefetch(),
            ),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {_ALBUM_LINK}"
            )

        assert card.entered == 1


class TestTheTimestampFlag:
    """`-play --timestamp` end to end: what reaches the queue, what is refused, and
    where each refusal lands relative to the join."""

    @staticmethod
    def _vc(
        *, playing: bool = False, paused: bool = False, ctx: Optional[MagicMock] = None
    ) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = playing
        vc.is_paused.return_value = paused
        vc.is_connected.return_value = True
        return in_authors_channel(vc, ctx)

    def _wire(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        *,
        live: bool = True,
        duration: Optional[int] = 210,
    ) -> MagicMock:
        mp = mock_mp()
        mp.current_song = MagicMock() if live else None
        music_bot.get_mp = MagicMock(return_value=mp)
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Test Song",
            requester=mock_ctx.author,
            duration=duration,
        )
        play_pipeline.queue_source = AsyncMock(return_value=qobj)
        play_pipeline.enqueue_single = AsyncMock()
        play_pipeline.interject_flow = AsyncMock()
        play_cmd.abandon_cold_start = AsyncMock()
        music_bot._command_error = AsyncMock()
        seams = MagicMock()
        seams.mp = mp
        seams.qobj = qobj
        seams.queue_source = play_pipeline.queue_source
        seams.enqueue_single = play_pipeline.enqueue_single
        seams.interject = play_pipeline.interject_flow
        seams.command_error = music_bot._command_error
        seams.abandon = play_cmd.abandon_cold_start
        return seams

    async def _play(
        self, music_bot: MusicBot, mock_ctx: MagicMock, url: str, *, cmd: Any = None
    ) -> None:
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
        ):
            await command_callback(cmd or MusicBot.play)(music_bot, mock_ctx, url=url)

    async def test_the_offset_reaches_the_resolve(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "--timestamp 1:32 never gonna give")

        seams.command_error.assert_not_awaited()
        assert seams.queue_source.await_args.kwargs["start_offset"] == 92
        seams.enqueue_single.assert_awaited_once()

    async def test_the_origin_is_the_song_alone(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The flag is stripped before `origin` is stamped: a leaked flag persists a
        user_input `-remove never gonna give` cannot match."""
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, '-ts 1:32 "never gonna give"')

        assert seams.queue_source.await_args.kwargs["origin"] == "never gonna give"

    async def test_a_malformed_flag_answers_and_queues_nothing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "--ts banana never gonna give")

        seams.queue_source.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "banana" in mock_ctx.send.call_args.kwargs["embed"].description

    async def test_a_playlist_link_is_refused_before_the_join(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Disconnected, so a refusal reaching the resolve would already have pulled
        the bot into a channel it then has to be torn out of."""
        seams = self._wire(music_bot, mock_ctx, live=False)
        mock_ctx.voice_client = None

        with patch("asyncio.create_task") as create_task:
            await self._play(
                music_bot,
                mock_ctx,
                "-ts 1:32 https://youtube.com/playlist?list=PL1",
            )

        create_task.assert_not_called()
        seams.queue_source.assert_not_awaited()
        seams.abandon.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert (
            "queues a playlist" in mock_ctx.send.call_args.kwargs["embed"].description
        )

    async def test_a_watch_link_carrying_a_list_is_not_refused(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The shape YouTube's share button emits while a playlist is queued: the
        `t=` on this link already starts its queued head, so the flag does too."""
        seams = self._wire(music_bot, mock_ctx)
        seams.queue_source.return_value = ResolvedPlaylist(
            tracks=[
                QueueObject(
                    webpage_url="https://yt.com/v=vid00000004",
                    title="S4",
                    requester=mock_ctx.author,
                    duration=210,
                )
            ]
        )
        play_pipeline.enqueue_playlist = AsyncMock()
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(
            music_bot,
            mock_ctx,
            "-ts 1:32 https://youtube.com/watch?v=vid00000004&list=PL1&index=4",
        )

        seams.command_error.assert_not_awaited()
        assert seams.queue_source.await_args.kwargs["start_offset"] == 92
        play_pipeline.enqueue_playlist.assert_awaited_once()

    async def test_a_time_past_the_end_queues_nothing(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx, duration=210)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "-ts 5:00 never gonna give")

        seams.enqueue_single.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "past the end" in mock_ctx.send.call_args.kwargs["embed"].description

    async def test_a_cold_start_refusal_tears_the_join_back_down(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The refusal needs the resolved duration, so it lands after the join —
        which must come down, and before the notice, like every other cold bail."""
        seams = self._wire(music_bot, mock_ctx, live=False, duration=210)
        mock_ctx.voice_client = None
        order: list[str] = []
        seams.abandon.side_effect = lambda *a, **k: order.append("abandon")
        mock_ctx.send.side_effect = lambda *a, **k: order.append("notice")

        loop = asyncio.get_event_loop()
        join = loop.create_future()
        join.set_result(None)

        def fake_create_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Future:
            coro.close()
            mock_ctx.voice_client = connected_vc(mock_ctx)
            return join

        with patch("asyncio.create_task", side_effect=fake_create_task):
            await self._play(music_bot, mock_ctx, "-ts 5:00 never gonna give")

        seams.enqueue_single.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert order == ["abandon", "notice"]

    async def test_an_unknown_duration_lets_the_offset_stand(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Livestreams report no duration, and an offset that cannot be checked is
        left to ffmpeg rather than refused on a guess."""
        seams = self._wire(music_bot, mock_ctx, duration=None)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "-ts 5:00 some 24/7 radio")

        seams.enqueue_single.assert_awaited_once()

    async def test_it_suppresses_the_dead_timestamp_warning(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The flag set the offset, so "starting from the beginning" would be flatly
        false beside a card reading `Starts at 1:32`."""
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(
            music_bot, mock_ctx, "-ts 1:32 https://youtu.be/dQw4w9WgXcQ?t=banana"
        )

        assert seams.enqueue_single.await_args.kwargs["warning"] is None

    async def test_without_the_flag_the_warning_still_ships(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "https://youtu.be/dQw4w9WgXcQ?t=banana")

        assert "banana" in seams.enqueue_single.await_args.kwargs["warning"]

    @pytest.mark.parametrize(
        "argument,mode",
        [
            ("--now -ts 1:32 song", PlayMode.NOW),
            ("-ts 1:32 --now song", PlayMode.NOW),
        ],
    )
    async def test_it_rides_along_with_now(
        self, music_bot: MusicBot, mock_ctx: MagicMock, argument: str, mode: PlayMode
    ) -> None:
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, argument)

        seams.interject.assert_awaited_once()
        assert seams.interject.await_args.kwargs["start_offset"] == 92

    async def test_playnow_carries_the_offset_through_its_own_spelling(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-playnow` forces the placement on the PARSED argument; re-rendering the
        query alone would drop the offset on the floor."""
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(
            music_bot, mock_ctx, "-ts 1:32 never gonna give", cmd=MusicBot.playnow
        )

        seams.interject.assert_awaited_once()
        assert seams.interject.await_args.kwargs["start_offset"] == 92

    async def test_playnext_carries_the_offset_and_keeps_its_placement(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(
            music_bot, mock_ctx, "-ts 1:32 never gonna give", cmd=MusicBot.playnext
        )

        seams.interject.assert_not_awaited()
        assert seams.queue_source.await_args.kwargs["start_offset"] == 92
        assert seams.enqueue_single.await_args.kwargs["placement"] is Placement.NEXT

    async def test_playnow_answers_a_malformed_flag(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Its own body, its own early return: without one the empty query becomes
        an empty YouTube search."""
        seams = self._wire(music_bot, mock_ctx)
        mock_ctx.voice_client = self._vc(playing=True, ctx=mock_ctx)

        await self._play(music_bot, mock_ctx, "--ts banana song", cmd=MusicBot.playnow)

        seams.interject.assert_not_awaited()
        seams.queue_source.assert_not_awaited()
        seams.command_error.assert_not_awaited()
        assert "banana" in mock_ctx.send.call_args.kwargs["embed"].description


class TestAnInterjectedOffsetIsSettledBeforeTheInterrupt:
    """`--now` stops what is playing, so every refusal the offset can draw has to
    land before interject() — a rejected offset must leave the song alone."""

    @pytest.fixture
    def live_mp(self) -> MagicMock:
        from src.musicplayer import InterjectOutcome

        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock(
            return_value=InterjectOutcome(
                interrupted_title="Original Song",
                resume_position=151,
                was_paused=False,
                returns_paused=False,
            )
        )
        return mp

    @pytest.fixture
    def live_vc(self, mock_ctx: MagicMock) -> MagicMock:
        vc = MagicMock(spec=discord.VoiceClient)
        vc.is_playing.return_value = True
        vc.is_paused.return_value = False
        return in_authors_channel(vc, mock_ctx)

    async def _run(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        url: str,
        *,
        prefetch: AsyncMock,
    ) -> None:
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch.object(YTDL, "prefetch_stream", new=prefetch),
        ):
            await command_callback(MusicBot.playnow)(music_bot, mock_ctx, url=url)

    async def test_a_time_past_the_end_leaves_the_song_playing(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        music_bot._command_error = AsyncMock()
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
                duration=60,
            )
        )
        prefetch = passthrough_prefetch()

        await self._run(music_bot, mock_ctx, "-ts 99:00 test", prefetch=prefetch)

        live_mp.interject.assert_not_awaited()
        live_vc.stop.assert_not_called()
        music_bot._command_error.assert_not_awaited()
        # And it did not pay an extraction it then discarded.
        prefetch.assert_not_awaited()
        assert "past the end" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_a_collection_is_refused_before_anything_resolves(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        music_bot.get_mp = MagicMock(return_value=live_mp)
        music_bot._command_error = AsyncMock()
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock()

        await self._run(
            music_bot,
            mock_ctx,
            "-ts 1:32 https://youtube.com/playlist?list=PL1",
            prefetch=AsyncMock(return_value=True),
        )

        live_mp.interject.assert_not_awaited()
        play_pipeline.queue_source.assert_not_awaited()
        music_bot._command_error.assert_not_awaited()
        assert (
            "queues a playlist" in mock_ctx.send.await_args.kwargs["embed"].description
        )

    async def test_an_accepted_offset_interjects_and_carries(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        live_mp: MagicMock,
        live_vc: MagicMock,
    ) -> None:
        """The refusals must not refuse the ordinary case."""
        music_bot.get_mp = MagicMock(return_value=live_mp)
        music_bot._command_error = AsyncMock()
        mock_ctx.voice_client = live_vc
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=x",
                title="Urgent",
                requester=mock_ctx.author,
                duration=210,
            )
        )

        await self._run(
            music_bot, mock_ctx, "-ts 1:32 test", prefetch=passthrough_prefetch()
        )

        resolve = play_pipeline.queue_source.await_args
        assert resolve is not None and resolve.kwargs["start_offset"] == 92
        live_mp.interject.assert_awaited_once()
        music_bot._command_error.assert_not_awaited()


class TestUnsupportedSpotifyLink:
    """A Spotify link the bot cannot queue is refused by parse_input, which runs
    before the cold path joins and before an interjection stops anything."""

    _ARTIST = "https://open.spotify.com/artist/1dfeR4HaWDbWqFHLkxsg1d"

    async def test_a_cold_play_never_joins(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.voice_client = None
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        play_pipeline.queue_source = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            patch.object(music_bot._plays, "cold_join") as cold_join,
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=self._ARTIST)

        cold_join.assert_not_called()
        play_pipeline.queue_source.assert_not_awaited()
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "Failed to queue song" in (embed.title or "")
        assert embed.description == (
            "Spotify 'artist' links aren't supported — try a track, playlist or "
            "album link."
        )

    async def test_play_now_never_interrupts_the_song(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.voice_client = playing_vc(mock_ctx)
        play_pipeline.queue_source = AsyncMock()

        with no_typing("src.commands.play.background_typing"):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._ARTIST}"
            )

        mp.interject.assert_not_awaited()
        play_pipeline.queue_source.assert_not_awaited()
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "Failed to play song now" in (embed.title or "")
        assert "aren't supported" in (embed.description or "")


class TestTheSpanCanSeeAnOffsetPlay:
    """A `-ts` play leaves `play.mode` at "normal" — only the offset differs — so
    without these attributes a trace cannot tell it from an ordinary play, and a
    refusal (which logs nothing) leaves no record it ran at all."""

    async def _play(self, music_bot: MusicBot, mock_ctx: MagicMock, url: str) -> None:
        mp = mock_mp()
        mp.current_song = None
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._command_error = AsyncMock()
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
                duration=210,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        play_cmd.abandon_cold_start = AsyncMock()
        mock_ctx.voice_client = connected_vc(mock_ctx)
        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=url)

    async def test_an_offset_play_stamps_the_offset(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        with recording_span() as span:
            await self._play(music_bot, mock_ctx, "--ts 1:32 never gonna give")
        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["play.mode"] == "normal"
        assert recorded["play.start_offset"] == 92

    async def test_an_ordinary_play_stamps_no_offset(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Absent, not zero: a trace filter for offset plays must not match every
        -play ever sent."""
        with recording_span() as span:
            await self._play(music_bot, mock_ctx, "never gonna give")
        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert "play.start_offset" not in recorded

    @pytest.mark.parametrize(
        "argument,reason",
        [
            ("--ts banana song", "bad_option"),
            ("--now --next song", "bad_option"),
            ("-now song", "dash_typo"),
            ("--ts 1:32", "no_query"),
            ("-ts 1:32 https://youtube.com/playlist?list=PL1", "offset_collection"),
        ],
    )
    async def test_every_refusal_records_why(
        self, music_bot: MusicBot, mock_ctx: MagicMock, argument: str, reason: str
    ) -> None:
        with recording_span() as span:
            await self._play(music_bot, mock_ctx, argument)
        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["play.refused"] == reason


class TestShortLinks:
    """A short link is resolved before the parse, and the ask keeps what was typed."""

    _SHORT = "https://spotify.link/AbCdEfGhIjK"
    _TARGET = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=abc"

    def _redirecting_session(self) -> MagicMock:
        response = MagicMock()
        response.status = 307
        response.headers = {"Location": self._TARGET}
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        return session

    async def test_the_target_is_queued_under_the_short_link_as_typed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """user_input keeps the short link, so a re-paste removes the song at
        ORIGIN; the source is the target's parse, so the song archives as
        Spotify."""
        from src.sources import SpotifySource, SourceType

        mock_ctx.voice_client = connected_vc(mock_ctx)
        music_bot.get_mp = MagicMock(return_value=mock_mp())
        play_pipeline.queue_source = AsyncMock(
            return_value=QueueObject(
                webpage_url="https://yt.com/v=1",
                title="Song",
                requester=mock_ctx.author,
            )
        )
        play_pipeline.enqueue_single = AsyncMock()
        music_bot._command_error = AsyncMock()

        with (
            no_typing("src.commands.play.background_typing"),
            no_slow_notice("src.commands.play.slow_resolve_notice"),
            patch(
                "src.short_links._get_session",
                return_value=self._redirecting_session(),
            ),
        ):
            await command_callback(MusicBot.play)(music_bot, mock_ctx, url=self._SHORT)

        music_bot._command_error.assert_not_awaited()
        call = play_pipeline.queue_source.await_args
        assert call is not None
        assert call.args[1] == SpotifySource(
            type=SourceType.TRACK, id="4uLU6hMCjMI75M1A2tKUQC"
        )
        assert call.kwargs["origin"] == self._SHORT

    async def test_play_now_resolves_before_it_interrupts(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """interject_flow is the second call site: an unresolved Spotify short link
        fails there before the playing song is stopped."""
        mp = mock_mp()
        mp.current_song = MagicMock()
        mp.interject = AsyncMock()
        music_bot.get_mp = MagicMock(return_value=mp)
        mock_ctx.voice_client = playing_vc(mock_ctx)
        play_pipeline.queue_source = AsyncMock()
        response = MagicMock()
        response.status = 200
        response.headers = {}
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)

        with (
            no_typing("src.commands.play.background_typing"),
            patch("src.short_links._get_session", return_value=session),
        ):
            await command_callback(MusicBot.play)(
                music_bot, mock_ctx, url=f"--now {self._SHORT}"
            )

        session.get.assert_called_once()
        mp.interject.assert_not_awaited()
        play_pipeline.queue_source.assert_not_awaited()
        embed = mock_ctx.send.await_args.kwargs["embed"]
        assert "Failed to play song now" in (embed.title or "")
        assert "doesn't lead to a song or playlist" in (embed.description or "")
