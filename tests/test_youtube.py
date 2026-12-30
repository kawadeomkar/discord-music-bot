"""Tests for src/youtube.py — YTDL config, yt_source, yt_stream, and stream cache."""

import asyncio
import json
import math
import signal
import copy
import pathlib
import contextlib
import logging
import redis.asyncio as aioredis
import pickle
from dataclasses import FrozenInstanceError, replace
from dataclasses import fields as dataclass_fields
import threading
import time
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Any, Optional, cast
from collections.abc import Awaitable, Callable, Iterator
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import discord
from opentelemetry import trace as trace_api
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from yarl import URL
import pytest
from redis.asyncio import Redis
from yt_dlp import utils as youtube_dl_utils
from yt_dlp.utils import DownloadError, UnsupportedError

from src import config, hostguard, wire
from src.redis_client import cache_set
from src import ytdlp_pool as ytdlp_pool_module
from src.telemetry import configure_worker_logging
from src.queue_item import NpCard, NpHostRef, QueueObject, SearchAsk
from src import youtube
from src.play_placement import ResolveWaitExpired
from src.guild_state import LoudnessMode
from src.youtube import (
    YTDL,
    Loudness,
    _audio_filters,
    _LOUDNESS_GAIN_CLAMP_DB,
    _LOUDNESS_TARGET_LUFS,
    _PEAK_LIMITER,
    _encode_bitrate_kbps,
    _loudness_cache_key,
    measure_loudness,
    normalize_gain_db,
    parse_ebur128_summary,
    YTDL_OPTS,
    _CANDIDATE_FIELDS,
    _DEGRADED_FORMAT_WARNED,
    _STREAM_CACHE_FIELDS,
    _cache_stream,
    _OGG_HEADER_PACKETS,
    _STREAM_CANDIDATES,
    _UNUSED_INFO_COLLECTIONS,
    _YT_PLAYLIST_TTL,
    _YT_SOURCE_FRESH_SECS,
    _YT_SOURCE_TTL,
    _source_cache_key,
    _source_entry_is_stale,
    _YTDL_FLAT_SEARCH_OPTS,
    _mine_audio_candidates,
    ExtractionError,
    _music_candidate_matches,
    _search_terms,
    _ytmusic_candidate_url,
    select_search_entry,
    _YTDL_PLAYLIST_OPTS,
    _YTDL_STREAM_OPTS,
    _YTDL_STREAM_SEARCH_OPTS,
    _enrich_queueobject,
    _playlist_tracks,
    _record_serving_format,
    _run_extract,
    ExtractRequest,
    _extract_once,
    _inflight_key,
    _queue_object_from_flat_entry,
    _slim_info,
    _EXTRACTOR_ARGS,
    _probe_stream_url,
    _UNCONFIRMED_STREAK_LIMIT,
    _UNCONFIRMED_STREAM_TTL,
    probe_path_looks_broken,
    StreamProbe,
    _stream_url_ttl,
    _ytdlp_extract,
    _YtdlpLogger,
    warm_worker,
    YTDLVideoInfo,
    YTDLVideoMetadata,
    YoutubePlaylist,
)
from tests.helpers import Ask, ask_of, noop_ffmpeg_init, settle

# Ask-time analytics for direct yt_source/yt_playlist calls — the command paths
# mint this at dispatch; both params are REQUIRED so a call site cannot forget.
_ANALYTICS: Ask = {"queued_at": 1752529000.5, "queue_position": 0}


@pytest.fixture(autouse=True)
def _suppress_ytdl_del(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch discord.AudioSource.__del__ to a no-op for every test in this module.

    YTDL tests stub FFmpegOpusAudio.__init__ so no FFmpeg spawns, leaving _process
    unset; GC then runs __del__ → cleanup() → _kill_process(), which reads it and
    raises AttributeError. Suppressing __del__ avoids that without touching src."""
    monkeypatch.setattr(discord.AudioSource, "__del__", lambda self: None)


@pytest.fixture(autouse=True)
def playable_urls(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Treat every stream URL as playable unless a test says otherwise.

    yt_stream() probes each URL before ffmpeg; unpatched that is a real HTTP call to
    a fake googlevideo host. Revocation tests set the mock's return_value to
    StreamProbe.DEAD, and probe-blocked tests to StreamProbe.UNCONFIRMED."""
    probe = AsyncMock(return_value=StreamProbe.PLAYABLE)
    monkeypatch.setattr("src.youtube._probe_stream_url", probe)
    return probe


async def _settle_stream_warms() -> None:
    """Drain the stream-cache warms yt_source starts and does not await. The reply
    is what stops waiting for them; every reader of that cache still joins."""
    await asyncio.gather(
        *tuple(youtube._INFLIGHT_STREAM_WARMS.values()), return_exceptions=True
    )


def _fake_ytdl_data(**overrides: Any) -> YTDLVideoInfo:
    base = {
        "url": f"https://r2.googlevideo.com/stream?expire={int(time.time()) + 7200}",
        "webpage_url": "https://www.youtube.com/watch?v=test",
        "title": "Test Song",
        "upload_date": "20240101",
        "duration": 180,
        "uploader": "Test Channel",
        "uploader_url": "",
        "thumbnail": "https://img.yt.com/test.jpg",
        "description": "",
        "tags": [],
        "view_count": 1000,
        "like_count": 100,
        "dislike_count": 5,
        "abr": 128,
        "asr": 44100,
        "acodec": "opus",
    }
    base.update(overrides)
    return cast(YTDLVideoInfo, base)


class TestYTDLGetItem:
    def test_getitem_returns_attribute(self, ytdl_instance: Callable[..., Any]) -> None:
        song = ytdl_instance()
        assert song["title"] == "Test Song"
        assert song["webpage_url"] == "https://www.youtube.com/watch?v=test"

    def test_getitem_returns_uploader(self, ytdl_instance: Callable[..., Any]) -> None:
        song = ytdl_instance()
        assert song["uploader"] == "Test Channel"


class TestYTDLDuration:
    def test_duration_uses_clock_format(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        # Same rendering as the progress bar's labels — not timedelta's
        # "0:03:00", which disagreed with the bar for the same song.
        song = ytdl_instance({"duration": 180})
        assert song.duration_label == "3:00"
        assert song.duration_secs == 180

    def test_duration_over_an_hour_keeps_hours(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance({"duration": 3725})
        assert song.duration_label == "1:02:05"

    def test_null_duration_does_not_raise(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        """yt-dlp sets "duration" to None (present, not absent) for livestreams
        and some age-gated videos. The old int(data.get("duration", "0")) got
        None past its default and raised TypeError, failing the whole
        construction."""
        song = ytdl_instance({"duration": None})
        assert song.duration_secs == 0
        assert song.duration_label == "0:00"

    def test_missing_duration_key_does_not_raise(
        self, ytdl_instance: Callable[..., Any], mock_channel: MagicMock
    ) -> None:
        data = _fake_ytdl_data()
        del data["duration"]
        with patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init):
            song = YTDL(
                mock_channel,
                data["url"],
                data=data,
                queued=QueueObject(
                    webpage_url=data["webpage_url"],
                    title="Test Song",
                    requester=MagicMock(),
                ),
            )
        assert song.duration_secs == 0


class TestYTDLElapsedSecs:
    """Elapsed-time tracking by counting YTDL.read() calls — deterministic, no
    time-mocking. Patches the parent FFmpegOpusAudio.read() (what super().read()
    resolves to) rather than the real _packet_iter, which noop_ffmpeg_init
    never sets up.

    Every count here is offset by _OGG_HEADER_PACKETS: the first two packets of any
    Ogg Opus stream are OpusHead and OpusTags, which discord.py yields like audio and
    YTDL deliberately does not count."""

    def test_zero_before_any_read(self, ytdl_instance: Callable[..., Any]) -> None:
        song = ytdl_instance()
        assert song.elapsed_secs == 0.0

    def test_increments_by_20ms_per_frame_with_data(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b"opus-frame"):
            for _ in range(_OGG_HEADER_PACKETS + 1):
                song.read()
        assert song.elapsed_secs == pytest.approx(0.02)

    def test_accumulates_across_multiple_reads(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b"opus-frame"):
            for _ in range(_OGG_HEADER_PACKETS + 5):
                song.read()
        assert song.elapsed_secs == pytest.approx(0.10)

    def test_does_not_increment_on_empty_read(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b""):
            song.read()
            song.read()
        assert song.elapsed_secs == 0.0

    def test_read_returns_underlying_data(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b"opus-frame"):
            assert song.read() == b"opus-frame"


class TestYTDLPositionSecs:
    """position_secs = start_offset + elapsed_secs — the single source of
    truth for every position surface (progress bar, Activity presence, pause
    confirmation), so a -ss/?t= song can't report different positions in
    different places."""

    def test_equals_elapsed_when_no_offset(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b"opus-frame"):
            for _ in range(_OGG_HEADER_PACKETS + 5):
                song.read()
        assert song.position_secs == song.elapsed_secs == pytest.approx(0.10)

    def test_includes_start_offset(self, ytdl_instance: Callable[..., Any]) -> None:
        song = ytdl_instance()
        song.start_offset = 90
        with patch.object(discord.FFmpegOpusAudio, "read", return_value=b"opus-frame"):
            for _ in range(_OGG_HEADER_PACKETS + 5):
                song.read()
        assert song.position_secs == pytest.approx(90.10)

    def test_offset_only_before_any_read(
        self, ytdl_instance: Callable[..., Any]
    ) -> None:
        song = ytdl_instance()
        song.start_offset = 90
        assert song.position_secs == 90.0


def _carried_queueobject_fields() -> set[str]:
    """QueueObject fields that must reach the playing YTDL, by name. Derived from
    the dataclass, so a field added tomorrow is covered by the guards below
    without any of them being edited. Anything not meant to cross is named here."""
    import dataclasses

    not_carried = {
        # The identity/metadata YTDL rebuilds from the yt-dlp payload itself.
        "webpage_url",
        "title",
        "duration",
        "uploader",
        "thumbnail",
        # Renamed at the boundary: ts -> start_offset (FFmpeg -ss seconds).
        "ts",
        # Empty by the time anything can stream the item: the resolve clears it.
        "search",
        # Read by the resolve and nowhere else: a playing song is already the
        # recording this named, so there is nothing left for it to steer.
        "isrc",
    }
    return {f.name for f in dataclasses.fields(QueueObject)} - not_carried


def _carried_bool_defaults() -> dict[str, bool]:
    """Every carried bool field with its default. A bool field has exactly one
    non-default value, so the reflective guard below cannot vary the bools
    against each other; the flip test does it one field at a time."""
    import dataclasses

    carried = _carried_queueobject_fields()
    return {
        f.name: f.default
        for f in dataclasses.fields(QueueObject)
        if f.name in carried and isinstance(f.default, bool)
    }


_CARRIED_BOOLS = _carried_bool_defaults()


class TestYtStreamCarriesTheQueueObjectsFields:
    """`YTDL.yt_stream` is where a queue entry becomes a playing song and one of the
    three sites a new field is silently dropped at. `user_input` is what `-remove`
    matches on, and a resume tail is rebuilt from the YTDL, so losing it here
    leaves the parked track un-removable by origin."""

    @staticmethod
    async def _played(qobj: QueueObject) -> YTDL:
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        with (
            patch("src.youtube._ytdlp_extract", return_value=_fake_ytdl_data()),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            return await YTDL.yt_stream(qobj, channel)

    async def test_user_input_survives_the_hop(self, mock_ctx: MagicMock) -> None:
        album = "https://open.spotify.com/album/abc123"
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            user_input=album,
        )

        assert (await self._played(qobj)).user_input == album

    def test_the_start_stamp_reaches_the_entry(
        self, ytdl_instance: Callable[..., Any], mock_ctx: MagicMock
    ) -> None:
        """The one ask field a playing song WRITES, asserted on a real source: the
        doubles re-implement this setter on their own type, so every loop test
        that stamps the start passes whether or not youtube.py's setter does.
        The stamp lands on the entry the source holds, not on the object the
        song was built from."""
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
        )
        song = ytdl_instance(queued=qobj)

        song.played_at = 5.0

        assert song.queued.played_at == 5.0
        assert song.played_at == 5.0
        assert qobj.played_at == 0.0

    async def test_no_queueobject_field_is_silently_left_behind(
        self, mock_ctx: MagicMock
    ) -> None:
        """The source HOLDS the entry it was queued from rather than copying it,
        so a field added to QueueObject tomorrow crosses by construction — the
        identity below is what that claim rests on. `ts` is the one field renamed
        at the boundary, so it is the one asserted by hand."""
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=45,
        )

        song = await self._played(qobj)

        assert song.queued is qobj
        # The one field renamed at the boundary.
        assert song.start_offset == 45

    async def test_every_carried_field_arrives(self, mock_ctx: MagicMock) -> None:
        """A field added to QueueObject and forgotten dies at playback, where every
        read of it happens. Compares values across the hop, and fails when one is
        left at its default — a field this test cannot see dropped is no guard."""
        import dataclasses

        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=45,
            user_input="typed",
            query_source="search",
            source_id="test",
            collection_id="PLtest123",
            interjected=True,
            is_resume=True,
            start_paused=True,
            persisted=False,
            played_at=12.5,
            is_restart=True,
            queued_at=99.5,
            queue_position=7,
            np_card=NpCard(
                message_id=555,
                channel_id=666,
                dedicated=True,
                host_ref=NpHostRef(
                    message=MagicMock(spec=discord.Message), own_embeds=[]
                ),
            ),
            resolved_from=SearchAsk(term="typed", isrc="GBAHS1600463", secs=234),
            stream_attempts=2,
            failed_format_ids=frozenset({"251"}),
        )

        carried = _carried_queueobject_fields()
        defaults = {
            f.name: f.default
            for f in dataclasses.fields(QueueObject)
            if f.default is not dataclasses.MISSING
        }
        undistinguished = sorted(
            name
            for name in carried
            if name in defaults and getattr(qobj, name) == defaults[name]
        )
        assert not undistinguished, (
            f"left at its default, so this test cannot see it dropped: "
            f"{undistinguished}. Give it a non-default value above."
        )

        song = await self._played(qobj)

        mismatched = {
            name: (getattr(qobj, name), getattr(song, name, "<<absent>>"))
            for name in sorted(carried)
            if getattr(song, name, "<<absent>>") != getattr(qobj, name)
        }
        assert not mismatched, f"dropped between QueueObject and YTDL: {mismatched}"

    @pytest.mark.parametrize("flipped", sorted(_CARRIED_BOOLS))
    async def test_each_bool_arrives_on_the_property_of_its_own_field(
        self, flipped: str, mock_ctx: MagicMock
    ) -> None:
        """One bool off its default while the rest hold theirs: a property
        reading a NEIGHBOUR's field then reads that field's default and the
        mismatch surfaces. The guard above sets every bool at once, where a
        crossed pair holding the same value reads back clean."""
        qobj = replace(
            QueueObject(
                webpage_url="https://www.youtube.com/watch?v=test",
                title="Test Song",
                requester=mock_ctx.author,
            ),
            **{flipped: not _CARRIED_BOOLS[flipped]},
        )

        song = await self._played(qobj)

        assert {name: getattr(song, name) for name in _CARRIED_BOOLS} == {
            name: getattr(qobj, name) for name in _CARRIED_BOOLS
        }

    async def test_persisted_survives_the_hop(self, mock_ctx: MagicMock) -> None:
        """`_neutralize_prefetch` reads `persisted` off the playing song to rebuild a
        QueueObject, so a YTDL without it raises on every `-play --now` over a
        COMPLETED prefetch and strands the claim. False is the value that matters:
        the crash-recovered head is NOT on the Redis list, and a rebuild defaulting
        to True writes it into the mirror, where its dequeue never LPOPs."""
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            persisted=False,
        )

        assert (await self._played(qobj)).persisted is False


class TestEnrichQueueObject:
    def test_returns_the_same_object_when_nothing_is_missing(
        self, mock_author: MagicMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Song",
            requester=mock_author,
            duration=120,
            uploader="Chan",
            thumbnail="https://img.yt.com/x.jpg",
        )
        assert (
            _enrich_queueobject(
                qobj, {"duration": 1, "uploader": "Other", "thumbnail": "https://i/y"}
            )
            is qobj
        )

    def test_leaves_the_object_it_was_handed_as_it_was(
        self, mock_author: MagicMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        filled = _enrich_queueobject(qobj, {"duration": 180})
        assert filled is not qobj
        assert (qobj.duration, filled.duration) == (None, 180)

    def test_sets_duration_when_none(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        qobj = _enrich_queueobject(qobj, {"duration": 180, "uploader": "Chan"})
        assert qobj.duration == 180

    def test_does_not_overwrite_existing_duration(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Song",
            requester=mock_author,
            duration=120,
        )
        qobj = _enrich_queueobject(qobj, {"duration": 999, "uploader": "Chan"})
        assert qobj.duration == 120

    def test_sets_uploader_when_none(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        qobj = _enrich_queueobject(qobj, {"uploader": "My Channel"})
        assert qobj.uploader == "My Channel"

    def test_does_not_overwrite_existing_uploader(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Song",
            requester=mock_author,
            uploader="Original",
        )
        qobj = _enrich_queueobject(qobj, {"uploader": "New Channel"})
        assert qobj.uploader == "Original"

    def test_handles_missing_keys_gracefully(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        qobj = _enrich_queueobject(qobj, {})
        assert qobj.duration is None
        assert qobj.uploader is None
        assert qobj.thumbnail is None

    def test_sets_thumbnail_when_none(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        qobj = _enrich_queueobject(qobj, {"thumbnail": "https://img.yt.com/x.jpg"})
        assert qobj.thumbnail == "https://img.yt.com/x.jpg"

    def test_does_not_overwrite_existing_thumbnail(
        self, mock_author: MagicMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="Song",
            requester=mock_author,
            thumbnail="https://img.yt.com/original.jpg",
        )
        qobj = _enrich_queueobject(qobj, {"thumbnail": "https://img.yt.com/new.jpg"})
        assert qobj.thumbnail == "https://img.yt.com/original.jpg"

    def test_duration_cast_to_int(self, mock_author: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=1", title="Song", requester=mock_author
        )
        qobj = _enrich_queueobject(qobj, {"duration": 180.7})
        assert qobj.duration == 180
        assert isinstance(qobj.duration, int)


class TestYTDLOpts:
    def test_format_prefers_audio_only_then_small_muxed(self) -> None:
        """bestaudio is the healthy audio-only path; the ≤360p middle rung keeps the
        muxed fallback rung from streaming 1080p video
        just for ffmpeg -vn to discard."""
        assert YTDL_OPTS["format"] == "bestaudio/best[height<=360]/best"

    def test_noplaylist_is_true(self) -> None:
        assert YTDL_OPTS["noplaylist"] is True

    def test_source_address_is_ipv4_any(self) -> None:
        assert YTDL_OPTS["source_address"] == "0.0.0.0"

    def test_default_search_is_auto(self) -> None:
        # Default_search belongs to yt_source's unified search opts, not the stream opts
        assert _YTDL_STREAM_SEARCH_OPTS["default_search"] == "auto"
        assert "default_search" not in _YTDL_STREAM_OPTS

    def test_ytdlp_warnings_are_not_suppressed(self) -> None:
        """yt-dlp's warnings are the early-warning system for YouTube changing the rules
        ("formats skipped", "SABR-only experiment"). Silencing them again would mean the
        first sign of an outage is users reporting that songs stopped playing."""
        assert YTDL_OPTS["no_warnings"] is False
        assert isinstance(YTDL_OPTS["logger"], _YtdlpLogger)


class TestYtdlpLogger:
    def test_warnings_and_errors_reach_the_log(self) -> None:
        with patch("src.youtube.log") as mock_log:
            _YtdlpLogger().warning("web client https formats have been skipped")
            _YtdlpLogger().error("boom")
        assert "skipped" in mock_log.warning.call_args.args[0]
        assert "boom" in mock_log.error.call_args.args[0]

    def test_per_video_chatter_is_dropped(self) -> None:
        """One line per song for "Downloading android vr player API JSON" is noise."""
        with patch("src.youtube.log") as mock_log:
            _YtdlpLogger().debug("[debug] Loading youtube player")
            _YtdlpLogger().info("Downloading android vr player API JSON")
        mock_log.warning.assert_not_called()
        mock_log.error.assert_not_called()

    def test_retries_is_set(self) -> None:
        assert YTDL_OPTS["retries"] > 0

    def test_socket_timeout_is_set(self) -> None:
        assert YTDL_OPTS["socket_timeout"] > 0

    def test_extractor_args_include_youtube(self) -> None:
        assert "youtube" in YTDL_OPTS["extractor_args"]

    def test_extractor_args_point_at_pot_provider(self) -> None:
        """The bgutil plugin is what lets the fallback client serve audio;
        losing this key silently reverts the fallback to token-less (video-only)."""
        pot_args = YTDL_OPTS["extractor_args"]["youtubepot-bgutilhttp"]
        assert pot_args["base_url"] == ["http://127.0.0.1:4416"]

    def test_stream_opts_have_format(self) -> None:
        assert _YTDL_STREAM_OPTS["format"] == "bestaudio/best[height<=360]/best"

    def test_unified_search_opts_carry_stream_format(self) -> None:
        """yt_source's single extraction must select a playable stream — the unified
        play path populates the ytdl:stream cache from
        the same call, which only works with the stream format ladder and its retry
        budget. Dropping the format key would silently revert to double extraction."""
        assert _YTDL_STREAM_SEARCH_OPTS["format"] == _YTDL_STREAM_OPTS["format"]
        assert _YTDL_STREAM_SEARCH_OPTS["retries"] == _YTDL_STREAM_OPTS["retries"]

    def test_no_verbose_or_rm_cachedir(self) -> None:
        for opts in (_YTDL_STREAM_SEARCH_OPTS, _YTDL_STREAM_OPTS):
            assert not opts.get("verbose")
            assert not opts.get("rm_cachedir")


class TestYTDLFfmpegOpts:
    def test_before_options_has_reconnect_flag(self) -> None:
        assert "-reconnect" in YTDL.FFMPEG_OPTS["before_options"]

    def test_options_strips_video(self) -> None:
        assert "-vn" in YTDL.FFMPEG_OPTS["options"]

    def test_options_override_discord_py_fec_pair(self) -> None:
        """discord.py's own `-fec true -packet_loss 15` precede `options` in the
        argv and ffmpeg keeps the last value, so both must trail, with these values."""
        options = YTDL.FFMPEG_OPTS["options"].split()
        assert options[options.index("-fec") + 1] == "false"
        assert options[options.index("-packet_loss") + 1] == "0"

    def test_before_options_retries_a_well_formed_5xx(self) -> None:
        """A plain `-reconnect` retries a truncated stream but not an HTTP error, so
        the ladder's own tier is the only thing that notices this flag going missing
        — and `just check` does not run it."""
        assert "-reconnect_on_http_error 5xx" in YTDL.FFMPEG_OPTS["before_options"]


class TestYTSource:
    async def test_yt_source_returns_queue_object(self, mock_ctx: MagicMock) -> None:
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=test123",
            "title": "Extracted Title",
        }

        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:test song",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert isinstance(result, QueueObject)
        assert result.title == "Extracted Title"
        assert result.webpage_url == "https://www.youtube.com/watch?v=test123"
        assert result.requester is mock_ctx.author

    async def test_yt_source_sets_thumbnail_fresh_extraction(
        self, mock_ctx: MagicMock
    ) -> None:
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=test123",
            "title": "Extracted Title",
            "thumbnail": "https://img.yt.com/test123.jpg",
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:test song",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        assert result.thumbnail == "https://img.yt.com/test123.jpg"

    async def test_yt_source_raises_when_no_data(self, mock_ctx: MagicMock) -> None:
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = None
            with pytest.raises(Exception, match="Could not find song"):
                await YTDL.yt_source(
                    mock_ctx.author,
                    "ytsearch:nothing",
                    query_source="youtube.com",
                    **_ANALYTICS,
                    user_input=None,
                    source_id="",
                    collection_id="",
                )

    async def test_yt_source_unsupported_url_gives_friendly_error(
        self, mock_ctx: MagicMock
    ) -> None:
        """yt-dlp raises UnsupportedError for an unrecognised site, wrapped in a
        DownloadError. _classify_ytdlp_error flattens that to an ExtractionError with
        .unsupported set, and yt_source keys off the flag for an actionable message."""
        url = "https://example.com/not-media"
        # Mirrors yt-dlp's own wrapping: a DownloadError carrying the cause in
        # exc_info. cast() because its ExcInfo type wants a non-None traceback we
        # don't have and don't need (only exc_info[1] is read). _ytdlp_extract runs
        # in-process here, so the worker-side classification runs for real.
        cause = UnsupportedError(url)
        wrapped = DownloadError(
            "ERROR: Unsupported URL", cast(Any, (type(cause), cause, None))
        )

        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.side_effect = wrapped
            with pytest.raises(Exception, match="isn't from a site I can play"):
                await YTDL.yt_source(
                    mock_ctx.author,
                    url,
                    query_source="youtube.com",
                    **_ANALYTICS,
                    user_input=None,
                    source_id="",
                    collection_id="",
                )

    async def test_yt_source_reraises_non_unsupported_extraction_error(
        self, mock_ctx: MagicMock
    ) -> None:
        """A yt-dlp failure that is not an unsupported-site error (e.g. a network
        failure) is re-raised untouched as the classified ExtractionError — only a
        genuine UnsupportedError is remapped to the friendly message. _command_error
        renders the ExtractionError via its user_message."""

        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.side_effect = DownloadError(
                "ERROR: unable to download webpage"
            )
            with pytest.raises(youtube.ExtractionError) as caught:
                await YTDL.yt_source(
                    mock_ctx.author,
                    "ytsearch:test",
                    query_source="youtube.com",
                    **_ANALYTICS,
                    user_input=None,
                    source_id="",
                    collection_id="",
                )
        assert caught.value.unsupported is False
        assert "unable to download webpage" in caught.value.message
        assert "isn't from a site I can play" not in str(caught.value)

    async def test_yt_source_picks_first_entry_from_playlist(
        self, mock_ctx: MagicMock
    ) -> None:
        fake_data = {
            "entries": [
                {
                    "webpage_url": "https://www.youtube.com/watch?v=entry1",
                    "title": "Entry One",
                    "_type": "video",
                },
                {
                    "webpage_url": "https://www.youtube.com/watch?v=entry2",
                    "title": "Entry Two",
                    "_type": "video",
                },
            ]
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:test",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert result.title == "Entry One"
        assert "entry1" in result.webpage_url

    async def test_yt_source_skips_playlist_type_entries(
        self, mock_ctx: MagicMock
    ) -> None:
        fake_data = {
            "entries": [
                {
                    "webpage_url": "https://www.youtube.com/playlist?list=abc",
                    "title": "A Playlist",
                    "_type": "playlist",
                },
                {
                    "webpage_url": "https://www.youtube.com/watch?v=real_video",
                    "title": "Real Video",
                    "_type": "video",
                },
            ]
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:test",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert result.title == "Real Video"

    async def test_yt_source_sets_user_input_fresh_extraction(
        self, mock_ctx: MagicMock
    ) -> None:
        """user_input is set to the search string on fresh extraction."""
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=test123",
            "title": "Song Title",
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "my search query",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        assert result.user_input == "my search query"

    async def test_yt_source_sets_user_input_cache_hit(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """user_input is set to the search string even on a Redis cache hit."""

        cached = {
            "webpage_url": "https://yt.com/v=cached",
            "title": "Cached Song",
            "duration": 120,
            "uploader": "Chan",
        }
        await fake_redis.set("ytdl:source:cached search", wire.dumps(cached), ex=3600)
        result = await YTDL.yt_source(
            mock_ctx.author,
            "cached search",
            redis=fake_redis,
            query_source="youtube.com",
            **_ANALYTICS,
            user_input=None,
            source_id="",
            collection_id="",
        )
        assert result.user_input == "cached search"

    async def test_yt_source_sets_thumbnail_cache_hit(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """thumbnail is restored from the cached entry on a Redis cache hit."""

        cached = {
            "webpage_url": "https://yt.com/v=cached",
            "title": "Cached Song",
            "duration": 120,
            "uploader": "Chan",
            "thumbnail": "https://img.yt.com/cached.jpg",
        }
        await fake_redis.set("ytdl:source:cached search", wire.dumps(cached), ex=3600)
        result = await YTDL.yt_source(
            mock_ctx.author,
            "cached search",
            redis=fake_redis,
            query_source="youtube.com",
            **_ANALYTICS,
            user_input=None,
            source_id="",
            collection_id="",
        )
        assert result.thumbnail == "https://img.yt.com/cached.jpg"

    async def test_a_resolved_song_carries_the_ids_of_the_ask(
        self, mock_ctx: MagicMock
    ) -> None:
        """Stamped from the caller's own parse. Nothing downstream can rebuild
        them: the resolved URL does not name what was asked for whenever the ask
        was a search, a Spotify link or a short link."""
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
            "title": "Extracted Title",
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:test song",
                query_source="spotify.com",
                **_ANALYTICS,
                user_input=None,
                source_id="4cOdK2wGLETKBW3PvgPWqT",
                collection_id="37i9dQZF1DXcBWIGoYBM5M",
            )
        assert (result.source_id, result.collection_id) == (
            "4cOdK2wGLETKBW3PvgPWqT",
            "37i9dQZF1DXcBWIGoYBM5M",
        )

    async def test_a_cache_hit_takes_the_ids_from_this_caller(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """One ytdl:source entry answers every ask for that term, so the ids are
        not stored beside it — a second ask reaching the same song through its own
        link has to stay removable by that link."""
        cached = {
            "webpage_url": "https://yt.com/v=cached",
            "title": "Cached Song",
            "duration": 120,
            "uploader": "Chan",
        }
        await fake_redis.set("ytdl:source:shared term", wire.dumps(cached), ex=3600)

        result = await YTDL.yt_source(
            mock_ctx.author,
            "shared term",
            redis=fake_redis,
            query_source="spotify.com",
            **_ANALYTICS,
            user_input=None,
            source_id="secondAskTrack",
            collection_id="secondAskList",
        )

        assert (result.source_id, result.collection_id) == (
            "secondAskTrack",
            "secondAskList",
        )
        entry = json.loads(cast(bytes, await fake_redis.get("ytdl:source:shared term")))
        assert "source_id" not in entry and "collection_id" not in entry

    async def test_yt_source_caches_thumbnail_for_next_lookup(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """A fresh extraction's thumbnail is written to the cache, not just returned."""
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=test123",
            "title": "Song",
            "thumbnail": "https://img.yt.com/fresh.jpg",
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            await YTDL.yt_source(
                mock_ctx.author,
                "some search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        result = await YTDL.yt_source(
            mock_ctx.author,
            "some search",
            redis=fake_redis,
            query_source="youtube.com",
            **_ANALYTICS,
            user_input=None,
            source_id="",
            collection_id="",
        )
        assert result.thumbnail == "https://img.yt.com/fresh.jpg"

    async def test_yt_source_passes_timestamp(self, mock_ctx: MagicMock) -> None:
        fake_data = {
            "webpage_url": "https://www.youtube.com/watch?v=ts_test",
            "title": "Timestamped Song",
        }
        with patch("src.youtube.youtube_dl.YoutubeDL") as mock_cls:
            mock_cls.return_value.extract_info.return_value = fake_data
            result = await YTDL.yt_source(
                mock_ctx.author,
                "https://yt.com/watch?v=ts_test",
                ts=45,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert result.ts == 45

    async def test_yt_source_passes_download_flag(self, mock_ctx: MagicMock) -> None:
        fake_data = {
            "webpage_url": "https://yt.com/v=dl",
            "title": "Download Song",
        }
        with patch(
            "src.youtube._ytdlp_extract", return_value=fake_data
        ) as mock_extract:
            result = await YTDL.yt_source(
                mock_ctx.author,
                "https://yt.com/v=dl",
                download=True,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        # download rides on the request object, not a positional bool
        req = mock_extract.call_args[0][0]
        assert req.download is True
        assert result.title == "Download Song"


class TestYTPlaylistAnalytics:
    """yt_playlist builds every track complete — one ask time for the command, and
    a position per track derived from the head's."""

    @staticmethod
    def _entries(*ids: Optional[str]) -> dict[str, Any]:
        """One flat playlist reply. None is yt-dlp's deleted/private video; the
        empty string is an entry that arrives without an id."""
        return {
            "entries": [
                None
                if i is None
                else {"title": "no id"}
                if i == ""
                else {"id": i, "title": f"T{i}"}
                for i in ids
            ]
        }

    async def test_positions_count_up_from_the_head(self, mock_ctx: MagicMock) -> None:
        with patch(
            "src.youtube._ytdlp_extract", return_value=self._entries("a", "b", "c")
        ):
            playlist = await YTDL.yt_playlist(
                "https://yt.com/playlist?list=X",
                mock_ctx.author,
                query_source="youtube.com",
                queued_at=1752529000.5,
                queue_position=2,
                user_input="https://yt.com/playlist?list=PL1",
                collection_id="",
            )
        tracks = playlist.tracks
        assert [t.queue_position for t in tracks] == [2, 3, 4]
        assert all(t.queued_at == 1752529000.5 for t in tracks)
        assert all(t.query_source == "youtube.com" for t in tracks)

    async def test_skipped_entries_leave_no_gap_in_the_positions(
        self, mock_ctx: MagicMock
    ) -> None:
        """The offset counts tracks KEPT, not the loop index: yt-dlp emits a null
        entry for a deleted/private video, and an enumerate-based offset would
        archive positions nobody ever waited at (and skip a number entirely)."""
        with patch(
            "src.youtube._ytdlp_extract",
            # A deleted video, and one missing its ID — both skipped.
            return_value=self._entries("a", None, "b", "", "c"),
        ):
            playlist = await YTDL.yt_playlist(
                "https://yt.com/playlist?list=X",
                mock_ctx.author,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input="https://yt.com/playlist?list=PL1",
                collection_id="",
            )
        tracks = playlist.tracks
        assert [t.title for t in tracks] == ["Ta", "Tb", "Tc"]
        assert playlist.unavailable == 2
        assert [t.queue_position for t in tracks] == [0, 1, 2]


class TestYtPlaylistStampsIdentity:
    """Every track of one collection carries the collection's id and its own. A
    track's id is READ off the canonical URL the walk returned, so a cached walk
    stamps exactly what a fresh one does."""

    async def test_each_track_carries_its_own_video_id(
        self, mock_ctx: MagicMock
    ) -> None:
        """Off each row's own URL, never the head's: tracks that all claimed the
        first one's id would hand the whole playlist to one song's link."""
        ids = ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]
        with patch(
            "src.youtube._ytdlp_extract",
            return_value={"entries": [{"id": i, "title": f"T{i}"} for i in ids]},
        ):
            playlist = await YTDL.yt_playlist(
                "https://yt.com/playlist?list=X",
                mock_ctx.author,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input="https://yt.com/playlist?list=PLtest123",
                collection_id="PLtest123",
            )

        assert [t.source_id for t in playlist.tracks] == ids
        assert all(t.collection_id == "PLtest123" for t in playlist.tracks)


class TestExtractSingleflight:
    """One extraction per distinct query at a time, process-wide."""

    async def test_a_full_pool_slot_does_not_split_one_key_into_two_jobs(self) -> None:
        """The slot is taken inside the job for this reason. Awaited before the
        registry write, every caller for one key reads an empty registry while it
        queues and starts a job of its own — losing the single flight in a paste
        burst, which is the only time it is worth anything."""
        slot = asyncio.Semaphore(1)
        started = 0
        release = asyncio.Event()

        async def _extract(_request: Any) -> Any:
            nonlocal started
            started += 1
            await release.wait()
            return {"webpage_url": "https://yt.com/v=one", "url": "u"}

        with patch("src.youtube._run_extract", new=_extract):
            async with slot:  # the guild's only slot, held elsewhere
                callers = [
                    asyncio.ensure_future(
                        _extract_once(
                            "ytdl:source:same|full", MagicMock(), pool_slot=slot
                        )
                    )
                    for _ in range(3)
                ]
                for _ in range(5):
                    await asyncio.sleep(0)
                assert started == 0  # all three queued behind the held slot
            release.set()
            results = await asyncio.gather(*callers)

        assert started == 1
        assert all(r == results[0] for r in results)

    async def test_a_joiner_takes_no_slot_of_its_own(self) -> None:
        """The leader holds the worker. Charging its joiners lets one popular link
        exhaust a guild's budget with jobs that are not running."""
        slot = asyncio.Semaphore(1)
        release = asyncio.Event()

        async def _extract(_request: Any) -> Any:
            await release.wait()
            return {"webpage_url": "https://yt.com/v=two", "url": "u"}

        with patch("src.youtube._run_extract", new=_extract):
            leader = asyncio.ensure_future(
                _extract_once("ytdl:source:shared|full", MagicMock(), pool_slot=slot)
            )
            for _ in range(3):
                await asyncio.sleep(0)
            joiner = asyncio.ensure_future(
                _extract_once("ytdl:source:shared|full", MagicMock(), pool_slot=slot)
            )
            for _ in range(3):
                await asyncio.sleep(0)
            assert slot.locked()  # the leader's job, and only it
            release.set()
            assert await leader == await joiner

    async def test_the_leaders_cancellation_does_not_reach_a_joiner(self) -> None:
        """The key carries no guild, so the leader and a joiner are routinely
        different guilds. Guild A's -clear cancels its prefetch; published, that
        cancellation reaches guild B's playback loop, whose `except Exception`
        cannot catch CancelledError and whose loop() re-raises it — guild B sits in
        voice with a full queue and no player until a restart."""
        from src.youtube import _extract_once

        gate = asyncio.Event()

        async def _slow(_request: Any) -> dict[str, Any]:
            await gate.wait()
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_slow):
            leader = asyncio.create_task(_extract_once("k", MagicMock()))
            await asyncio.sleep(0)
            joiner = asyncio.create_task(_extract_once("k", MagicMock()))
            await asyncio.sleep(0)
            leader.cancel()
            await asyncio.sleep(0)
            gate.set()
            result = await joiner

        assert leader.cancelled()
        assert not joiner.cancelled()
        assert result == {"title": "shared"}

    # A joiner that re-reads a job that already failed never suspends, so a
    # regression spins the loop, which only pytest-timeout can interrupt.
    @pytest.mark.timeout(10)
    async def test_a_leaders_exhausted_slot_does_not_fail_its_joiners(
        self,
    ) -> None:
        """The key carries no guild, so the leader's guild budget is routinely not
        the joiner's. A joiner holds no worker and may hold no slot at all — the
        playback loop's own in-band resolve passes None — so inheriting the
        leader's refusal is one guild's paste burst killing another guild's song
        while every worker sits idle."""
        from src.youtube import _extract_once

        blocked = asyncio.Event()
        # Held until the joiners are parked on the leader's job: failing sooner,
        # the first joiner finds an empty registry and simply leads.
        expire = asyncio.Event()
        calls: list[int] = []

        class _FullSlot:
            async def __aenter__(self) -> None:
                blocked.set()
                await expire.wait()
                raise ResolveWaitExpired(120.0)

            async def __aexit__(self, *_: Any) -> None:
                return None

        async def _extract(_request: Any) -> dict[str, Any]:
            calls.append(1)
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_extract):
            leader = asyncio.create_task(
                _extract_once("k", MagicMock(), pool_slot=_FullSlot())
            )
            async with asyncio.timeout(2):
                await blocked.wait()
            # Three, not one: with a single joiner, re-electing every joiner in
            # turn and re-electing one are the same count.
            joiners = [
                asyncio.create_task(_extract_once("k", MagicMock())) for _ in range(3)
            ]
            await settle()
            expire.set()
            with pytest.raises(ResolveWaitExpired):
                await leader
            async with asyncio.timeout(2):
                results = await asyncio.gather(*joiners)
            assert results == [{"title": "shared"}] * 3

        # The leader never reached yt-dlp, so the one re-elected joiner is the only
        # extraction that ran, and the other two joined it.
        assert calls == [1]

    async def test_an_abandoned_job_still_answers_the_callers_that_stayed(
        self,
    ) -> None:
        """The extraction is a task rather than an inline await, so the leader
        walking away does not take the work with it — every joiner is still served
        by the one job, which is the collapse this exists to provide."""
        from src.youtube import _extract_once

        gate = asyncio.Event()
        calls = 0

        async def _slow(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_slow):
            leader = asyncio.create_task(_extract_once("k", MagicMock()))
            await asyncio.sleep(0)
            joiners = [
                asyncio.create_task(_extract_once("k", MagicMock())) for _ in range(3)
            ]
            await asyncio.sleep(0)
            leader.cancel()
            await asyncio.sleep(0)
            gate.set()
            results = await asyncio.gather(*joiners)

        assert calls == 1
        assert results == [{"title": "shared"}] * 3

    async def test_a_joiner_sees_the_leaders_failure_as_that_failure(self) -> None:
        """A failure answers the joiner's query too — as the error it was, not as a
        None the caller would render as "Could not find song"."""
        from src.youtube import ExtractionError, _extract_once

        gate = asyncio.Event()

        async def _boom(_request: Any) -> dict[str, Any]:
            await gate.wait()
            raise ExtractionError("nope")

        with patch("src.youtube._run_extract", new=_boom):
            leader = asyncio.create_task(_extract_once("k", MagicMock()))
            await asyncio.sleep(0)
            joiner = asyncio.create_task(_extract_once("k", MagicMock()))
            await asyncio.sleep(0)
            gate.set()
            with pytest.raises(youtube.ExtractionError):
                await joiner
            with pytest.raises(youtube.ExtractionError):
                await leader

    async def test_identical_concurrent_queries_extract_once(self) -> None:
        """Requests resolve concurrently now, so N users pasting the same trending
        link is N identical jobs against a FIFO pool of four workers, all racing to
        write the same cache entry."""
        from src.youtube import _extract_once

        gate = asyncio.Event()
        calls = 0

        async def _slow(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_slow):
            request = MagicMock()
            waiters = [
                asyncio.create_task(_extract_once("k", request)) for _ in range(4)
            ]
            await asyncio.sleep(0)
            gate.set()
            results = await asyncio.gather(*waiters)

        assert calls == 1
        assert all(r == {"title": "shared"} for r in results)

    async def test_a_failure_is_not_replayed_by_the_next_caller(self) -> None:
        """The waiters share the winner's exception — retrying it N times is the
        pile-up this exists to prevent — but the entry goes before the result is
        published, so the call AFTER extracts again."""
        from src.youtube import ExtractionError, _extract_once

        calls = 0

        async def _boom(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise ExtractionError("nope")

        with patch("src.youtube._run_extract", new=_boom):
            for _ in range(2):
                with pytest.raises(youtube.ExtractionError):
                    await _extract_once("k", MagicMock())

        assert calls == 2

    async def test_a_completed_extraction_is_not_replayed_by_the_next_caller(
        self,
    ) -> None:
        """The success half of the same rule: the entry goes before the result is
        published, so a caller arriving afterwards extracts fresh. That is what makes
        the playback loop's re-extraction after a DEAD probe a NEW job — rejoining
        would hand it back the URL that just failed."""
        from src.youtube import _extract_once

        calls = 0

        async def _once(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {"title": "fresh"}

        with patch("src.youtube._run_extract", new=_once):
            for _ in range(2):
                await _extract_once("k", MagicMock())

        assert calls == 2

    async def test_different_profiles_of_one_query_do_not_share_a_job(self) -> None:
        """The profile is part of the key because the results are not
        interchangeable: a flat entry's `url` is the watch page, a processed one's is
        the googlevideo CDN URL. Sharing one job between them would persist a CDN URL
        as a song's identity — into ytdl:source, the queue, and play_history."""
        from src.youtube import _extract_once

        gate = asyncio.Event()
        calls = 0

        async def _slow(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_slow):
            waiters = [
                asyncio.create_task(
                    _extract_once(_inflight_key("ytdl:source:q", profile), MagicMock())
                )
                for profile in ("full", "flat", "stream")
            ]
            await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(*waiters)

        assert calls == 3

    async def test_one_profile_of_one_query_still_collapses(self) -> None:
        """The keying change must not cost the collapse it exists to provide."""
        from src.youtube import _extract_once

        gate = asyncio.Event()
        calls = 0

        async def _slow(_request: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"title": "shared"}

        with patch("src.youtube._run_extract", new=_slow):
            waiters = [
                asyncio.create_task(
                    _extract_once(_inflight_key("ytdl:source:q", "full"), MagicMock())
                )
                for _ in range(4)
            ]
            await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(*waiters)

        assert calls == 1


class TestSearchEntrySelection:
    """Which of a search's entries gets played. The old rule — first non-playlist
    entry — accepted a result yt-dlp had selected no format for, which then failed at
    stream time looking unrelated to the search."""

    async def _pick(self, mock_ctx: MagicMock, entries: list[Any]) -> QueueObject:
        with patch(
            "src.youtube._ytdlp_extract",
            return_value={"_type": "playlist", "entries": entries},
        ):
            return await YTDL.yt_source(
                mock_ctx.author,
                "some song",
                query_source="search",
                **_ANALYTICS,
                user_input="some song",
                source_id="",
                collection_id="",
            )

    async def test_an_entry_without_a_stream_url_is_passed_over(
        self, mock_ctx: MagicMock
    ) -> None:
        formatless = {"webpage_url": "https://yt.com/v=noformat", "title": "No Format"}
        playable = _fake_ytdl_data(webpage_url="https://yt.com/v=ok", title="Playable")

        result = await self._pick(mock_ctx, [formatless, playable])

        assert result.title == "Playable"

    async def test_playlists_and_null_entries_are_still_skipped(
        self, mock_ctx: MagicMock
    ) -> None:
        playable = _fake_ytdl_data(webpage_url="https://yt.com/v=ok", title="Playable")

        result = await self._pick(
            mock_ctx, [None, {"_type": "playlist", "url": "https://x"}, playable]
        )

        assert result.title == "Playable"

    async def test_the_first_entry_still_wins_when_none_carries_a_url(
        self, mock_ctx: MagicMock
    ) -> None:
        """The fallback is the old rule, so an entry shape this code does not
        recognise plays as before rather than failing outright."""
        first = {"webpage_url": "https://yt.com/v=first", "title": "First"}
        second = {"webpage_url": "https://yt.com/v=second", "title": "Second"}

        result = await self._pick(mock_ctx, [first, second])

        assert result.title == "First"


class TestYTSourceTermLadder:
    """A Spotify track resolves through its ISRC first and its title second. The
    fallback exists because an ISRC finds nothing at all for anything the label
    never uploaded an art track for."""

    _FOUND = {
        "webpage_url": "https://www.youtube.com/watch?v=art",
        "title": "Shape of You",
        "url": "https://cdn/art",
        "duration": 234,
    }

    @staticmethod
    def _answers(mapping: dict[str, Any]) -> Any:
        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            return mapping.get(search)

        return extract

    async def test_the_isrc_search_resolves_and_the_title_is_never_asked(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            return self._FOUND

        with patch("src.youtube._extract_for_source", new=extract):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:Shape of You Ed Sheeran",
                query_source="spotify",
                **_ANALYTICS,
                user_input=None,
                isrc="GBAHS1600463",
                source_id="",
                collection_id="",
            )

        assert asked == ['ytsearch:"GBAHS1600463"']
        assert result.duration == 234

    async def test_an_isrc_that_finds_nothing_falls_through_to_the_title(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            return None if search.startswith('ytsearch:"') else self._FOUND

        with patch("src.youtube._extract_for_source", new=extract):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:Shape of You Ed Sheeran",
                query_source="spotify",
                **_ANALYTICS,
                user_input=None,
                isrc="GBAHS1600463",
                source_id="",
                collection_id="",
            )

        assert asked == [
            'ytsearch:"GBAHS1600463"',
            "ytsearch:Shape of You Ed Sheeran",
        ]
        assert result.title == "Shape of You"

    async def test_the_last_term_raises_what_it_always_raised(
        self, mock_ctx: MagicMock
    ) -> None:
        """The ladder swallows a miss only while it has somewhere to go. The
        caller's error path is unchanged."""

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            return None

        with (
            patch("src.youtube._extract_for_source", new=extract),
            pytest.raises(Exception, match="Could not find song"),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:nothing at all",
                query_source="spotify",
                **_ANALYTICS,
                user_input=None,
                isrc="GBAHS1600463",
                source_id="",
                collection_id="",
            )

    async def test_each_term_caches_under_its_own_key(
        self, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        """The fallback is spent once per track per TTL: the second play reads the
        title term's entry rather than re-asking for the ISRC."""
        calls: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            calls.append(search)
            return None if search.startswith('ytsearch:"') else self._FOUND

        with patch("src.youtube._extract_for_source", new=extract):
            for _ in range(2):
                await YTDL.yt_source(
                    mock_ctx.author,
                    "ytsearch:Shape of You Ed Sheeran",
                    query_source="spotify",
                    **_ANALYTICS,
                    user_input=None,
                    isrc="GBAHS1600463",
                    redis=fake_redis,
                    source_id="",
                    collection_id="",
                )

        # The ISRC miss is not cached — only a resolve writes an entry — so it is
        # re-asked, and the title term is not.
        assert calls.count("ytsearch:Shape of You Ed Sheeran") == 1

    async def test_a_term_nothing_is_indexed_under_costs_one_call(
        self, mock_ctx: MagicMock
    ) -> None:
        """An empty search does not become a result by being asked a second time
        processed, and the ISRC rung misses by design. Checked against the live
        service: a code nothing is indexed under answers with a playlist of no
        entries, where a real one answers with exactly one."""
        asked: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            if search.startswith('ytsearch:"'):
                return {"_type": "playlist", "entries": []}
            return self._FOUND

        with patch("src.youtube._extract_for_source", new=extract):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "Shape of You Ed Sheeran",
                query_source="spotify",
                **_ANALYTICS,
                user_input=None,
                isrc="GBAHS1600463",
                flat=True,
                expected_duration=233,
                source_id="",
                collection_id="",
            )

        assert asked.count('ytsearch:"GBAHS1600463"') == 1
        assert result.duration == 234

    async def test_the_flat_fallback_keeps_the_length_its_choice(
        self, mock_ctx: MagicMock
    ) -> None:
        """A flat entry too thin to play falls through to a processed extraction of
        the SAME widened term, so the length still chooses there. One result would
        hand that resolve YouTube's top-ranked video instead."""
        asked: list[tuple[str, str]] = []
        live = {"_type": "playlist", "entries": [{"id": "x", "title": "L", "url": "u"}]}

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            flat = request.opts is youtube._YTDL_FLAT_SEARCH_OPTS
            asked.append(("flat" if flat else "processed", search))
            return live if flat else self._FOUND

        with patch("src.youtube._extract_for_source", new=extract):
            await YTDL.yt_source(
                mock_ctx.author,
                "Shape of You Ed Sheeran",
                query_source="spotify",
                **_ANALYTICS,
                user_input=None,
                flat=True,
                expected_duration=233,
                source_id="",
                collection_id="",
            )

        widened = f"ytsearch{youtube._DURATION_MATCH_RESULTS}:Shape of You Ed Sheeran"
        assert asked == [("flat", widened), ("processed", widened)]


class TestIsrcLength:
    """An ISRC names one recording. Measured over 118 Spotify tracks: one ISRC
    search answered with a 176 s upload for Kesariya, a 268 s recording, and the
    title term behind it found the right one."""

    _ISRC = 'ytsearch:"INS172203702"'
    _TERM = "ytsearch:Kesariya Pritam Arijit Singh Amitabh Bhattacharya"
    _CLIP = {
        "webpage_url": "https://www.youtube.com/watch?v=clip1234567",
        "title": 'Kesariya (From "Brahmastra")',
        "url": "https://cdn/clip",
        "duration": 176,
        "uploader": "Top Bollywood songs",
    }
    _SONG = {
        "webpage_url": "https://www.youtube.com/watch?v=song1234567",
        "title": "Kesariya - Film Version",
        "url": "https://cdn/song",
        "duration": 262,
    }

    async def _resolve(
        self, mock_ctx: MagicMock, expected: Optional[int], asked: list[str], **kw: Any
    ) -> QueueObject:
        answers = {self._ISRC: self._CLIP, self._TERM: self._SONG}

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            return answers.get(search)

        with patch("src.youtube._extract_for_source", new=extract):
            return await YTDL.yt_source(
                mock_ctx.author, self._TERM, query_source="spotify", **_ANALYTICS,
                user_input=None, isrc="INS172203702", expected_duration=expected,
                source_id="", collection_id="", **kw,
            )  # fmt: skip

    @pytest.mark.parametrize(
        ("expected", "url", "asked_title"),
        [
            (268, "https://www.youtube.com/watch?v=song1234567", True),
            # Inside the tolerance either way: the ISRC's answer stands.
            (176 + 10, "https://www.youtube.com/watch?v=clip1234567", False),
            (176 - 10, "https://www.youtube.com/watch?v=clip1234567", False),
            # No length known: nothing to check it against.
            (None, "https://www.youtube.com/watch?v=clip1234567", False),
        ],
        ids=["mis-tagged", "at-tolerance-over", "at-tolerance-under", "no-length"],
    )
    async def test_an_isrc_answer_of_another_length_falls_to_the_title(
        self,
        mock_ctx: MagicMock,
        expected: Optional[int],
        url: str,
        asked_title: bool,
    ) -> None:
        asked: list[str] = []
        got = await self._resolve(mock_ctx, expected, asked)
        assert got.webpage_url == url
        assert (self._TERM in asked) is asked_title

    async def test_the_title_term_is_not_held_to_the_length(
        self, mock_ctx: MagicMock
    ) -> None:
        """The title term is the ladder's last word: its single processed result
        is what the ask always got, whatever its length."""
        asked: list[str] = []
        with patch.dict(self._SONG, {"duration": 400}):
            got = await self._resolve(mock_ctx, 268, asked)
        assert got.webpage_url == "https://www.youtube.com/watch?v=song1234567"

    async def test_the_decline_is_on_the_span(self, mock_ctx: MagicMock) -> None:
        span = MagicMock()
        with patch("src.youtube.trace.get_current_span", return_value=span):
            await self._resolve(mock_ctx, 268, [])
        assert (
            call("ytdl.isrc_length_mismatch", True) in span.set_attribute.call_args_list
        )


class TestMusicSearchFallback:
    """A signed-out `ytsearch` whose top results hold age-restricted content comes
    back EMPTY — `estimatedResults: 0` and a "Confirm your age" card — and yt-dlp
    hands the caller no way to tell that from a query with no matches. Music search
    answers the same query normally, so an exhausted ladder asks it once.
    See docs/ARCHITECTURE.md#the-music-search-fallback."""

    _MUSIC_URL = "https://music.youtube.com/search?q=xvi+akiaura"
    _FOUND = {
        "webpage_url": "https://www.youtube.com/watch?v=kSAEcjWWuew",
        "title": "XVI",
        "url": "https://cdn/xvi",
        "duration": 244,
    }
    # The shape music search answers with: album and channel pages interleaved with
    # the tracks, ahead of them.
    _MUSIC_RESULT = {
        "entries": [
            {"ie_key": "YoutubeTab", "id": "MPREb_2Kryrn9iVK0", "title": None},
            {"ie_key": "YoutubeTab", "id": "UCTuxLS8YPPDUn8xtwItOt_g", "title": None},
            # A titled album page with an eleven-character id: the relevance gate
            # and the length check both admit it, so the kind is the only thing
            # that rejects it. Music search titles album results like this.
            {"ie_key": "YoutubeTab", "id": "OLAK5uy_abc", "title": "XVI"},
            # Right kind and a matching title, wrong id: only the length check
            # rejects it, and watch?v=short resolves to nothing.
            {"ie_key": "Youtube", "id": "short", "title": "XVI akiaura"},
            {
                "ie_key": "Youtube",
                "id": "kSAEcjWWuew",
                "title": "XVI",
                "artists": "akiaura, LONOWN & DJ Pointless",
            },
            {"ie_key": "Youtube", "id": "UH8OV1D091Q", "title": "also playable"},
        ]
    }

    def _extract(
        self,
        answers: dict[str, Any],
        asked: list[str],
        requests: Optional[list[tuple[str, Any]]] = None,
    ) -> Any:
        """The extraction double: answers by search string, records what was asked,
        and, given `requests`, the single-flight key and request of every call."""

        async def extract(key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            if requests is not None:
                requests.append((key, request))
            return answers.get(search)

        return extract

    @pytest.mark.parametrize("flat", [False, True], ids=["dequeue", "fast-ack"])
    async def test_the_music_ask_is_flat_and_the_candidate_is_not(
        self, mock_ctx: MagicMock, flat: bool
    ) -> None:
        """FLAT is what keeps one age-restricted track in the result set from
        raising for the whole search; the candidate is a link and resolves
        processed. Both hold from the fast-ack shape (flat=True) too."""
        asked: list[str] = []
        requests: list[tuple[str, Any]] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source",
            new=self._extract(answers, asked, requests),
        ):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                flat=flat,
                source_id="",
                collection_id="",
            )

        assert result.title == "XVI"
        music = [(k, r) for k, r in requests if r.url == self._MUSIC_URL]
        assert len(music) == 1
        key, request = music[0]
        assert request.opts is youtube._YTDL_FLAT_SEARCH_OPTS
        assert request.music_search is True
        assert key.endswith("|music")
        candidate = [r for _k, r in requests if "kSAEcjWWuew" in r.url]
        assert len(candidate) == 1
        assert candidate[0].opts is youtube._YTDL_STREAM_SEARCH_OPTS

    async def test_the_candidate_carries_the_asks_ids_not_its_own(
        self, mock_ctx: MagicMock
    ) -> None:
        """This path resolves a URL nobody typed, so it is the one place the two
        could diverge silently: `source_id` stays the Spotify track the ask named,
        while `played_id` reads the watch URL music search found. A `-remove` of
        the pasted link has to reach the song whatever it resolved to."""
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="spotify.com",
                **_ANALYTICS,
                user_input="https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
                source_id="4cOdK2wGLETKBW3PvgPWqT",
                collection_id="",
            )

        assert result.source_id == "4cOdK2wGLETKBW3PvgPWqT"
        assert result.collection_id == ""
        assert result.played_id == "kSAEcjWWuew"

    async def test_a_song_music_search_found_is_cached_under_the_ask(
        self, mock_ctx: MagicMock, fake_redis: Any
    ) -> None:
        """The candidate's own entry is keyed by its watch URL, which a repeat of
        the same ask never reads: without this every repeat pays the walled
        search and music search again, for exactly the songs people replay."""
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            first = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                redis=fake_redis,
                source_id="",
                collection_id="",
            )
            asked.clear()
            again = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                redis=fake_redis,
                source_id="",
                collection_id="",
            )

        assert asked == []
        assert again.webpage_url == first.webpage_url
        assert again.title == "XVI"
        ttl = await fake_redis.ttl(youtube._source_cache_key("ytsearch:xvi akiaura"))
        assert 0 < ttl <= youtube._YT_SOURCE_TTL

    async def test_an_exhausted_ladder_resolves_what_music_search_found(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }

        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert result.title == "XVI"
        assert result.duration == 244
        # The ytsearch term first, then music search, then the candidate as a LINK.
        assert asked == [
            "ytsearch:xvi akiaura",
            self._MUSIC_URL,
            "https://www.youtube.com/watch?v=kSAEcjWWuew",
        ]

    async def test_the_album_and_channel_entries_are_never_chosen(
        self, mock_ctx: MagicMock
    ) -> None:
        """They are not `_type` "playlist", so select_search_entry would take one,
        and queueing it plays nothing. The two tracks sit BEHIND them in the
        fixture, so a filter that only skipped `_type` would return an album."""
        asked: list[str] = []
        with patch(
            "src.youtube._extract_for_source",
            new=self._extract({self._MUSIC_URL: self._MUSIC_RESULT}, asked),
        ):
            got = await _ytmusic_candidate_url("ytsearch:xvi akiaura")
        assert got == "https://www.youtube.com/watch?v=kSAEcjWWuew"

    async def test_a_result_holding_no_track_is_no_candidate(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []
        only_albums = {
            "entries": [{"ie_key": "YoutubeTab", "id": "MPREb_x", "title": None}]
        }
        with patch(
            "src.youtube._extract_for_source",
            new=self._extract({self._MUSIC_URL: only_albums}, asked),
        ):
            assert await _ytmusic_candidate_url("ytsearch:xvi akiaura") is None

    @pytest.mark.parametrize(
        ("query", "title", "artists", "wanted"),
        [
            # The artist is in the artist column, the song in the title.
            ("xvi akiaura", "XVI", "akiaura, LONOWN & DJ Pointless", True),
            # Live, 2026-10-06: the original is titled without its artist.
            ("just your doll snow strippers", "Just Your Doll", "Snow Strippers", True),
            # Every title below is one music search really answered these with.
            # The one-shared-word gate took the first three: "song", "favorite"
            # adjacent, and "999".
            (
                "zzzzqqqq no such song anywhere 98765",
                "Listen from https://audiomack.com/ugobueze/song/ijere-mmanwu",
                "",
                False,
            ),
            (
                "my favourite song that does not exist",
                "This Is Not The Song I Wrote (feat. Joey Dosik & Jacob Jeffries)",
                "",
                False,
            ),
            ("the zzzqqq nonexistent track 999", "999 (feat. K9rdz21)", "", False),
            # Three of four words shared, and every one of them a stopword: counted,
            # they would carry the ask on their own.
            ("you and the night", "You And The Song", "", False),
            ("zzzzqqqq no such song anywhere 98765", "Nursery Songs ", "", False),
            ("u2", "Beautiful Day", "U2", False),  # no word long enough to match
            # What the floor is FOR: a two-letter word is shared by too much to
            # mean anything, and matching on it plays the wrong artist entirely.
            ("u2 akiaura", "U2 - With Or Without You", "", False),
            ("xvi akiaura", None, "akiaura", False),  # an album page
            # Renditions the ask did not name: music search ranked these first.
            (
                "just your doll snow strippers",
                "Snow Strippers  - Just Your Doll (karaoke)",
                "Lemmy Caution Karaoke",
                False,
            ),
            (
                "just your doll snow strippers",
                "NIGHTCORE - Snow Strippers - Just Your Doll",
                "NinjaspeedPD",
                False,
            ),
            (
                "just your doll snow strippers",
                "Snow Strippers - Live at Washington D.C [FULL SET | 1/8/26]",
                "gloss",
                False,
            ),
            # ...and one the ask did name.
            (
                "just your doll karaoke",
                "Snow Strippers - Just Your Doll (karaoke)",
                "Lemmy Caution Karaoke",
                True,
            ),
        ],
        ids=[
            "artist-in-its-column",
            "title-without-artist",
            "stopword-in-a-url",
            "stopwords-only",
            "one-of-three",
            "only-stopwords-shared",
            "plural-of-a-stopword",
            "no-usable-word",
            "short-word-is-not-a-match",
            "titleless",
            "karaoke",
            "nightcore",
            "live-set",
            "rendition-asked-for",
        ],
    )
    def test_a_candidate_has_to_share_a_word_with_the_ask(
        self, query: str, title: Any, artists: str, wanted: bool
    ) -> None:
        named = youtube._match_tokens(query) & youtube._match_tokens(artists)
        assert (
            _music_candidate_matches(
                query, title, artists, ask_artists=frozenset(named), corroborated=True
            )
            is wanted
        )

    async def test_an_unrelated_candidate_is_declined(
        self, mock_ctx: MagicMock
    ) -> None:
        """Music search never answers with nothing, so "a candidate exists" cannot be
        the test — the ask keeps the answer it earned instead of playing a stranger."""
        asked: list[str] = []
        # The title music search really answered this nonsense with. It shares
        # "song" with the ask, which the one-shared-word gate accepted.
        unrelated = {
            "entries": [
                {
                    "ie_key": "Youtube",
                    "id": "NHmXV8GXN4a",
                    "title": "Listen from https://audiomack.com/ugobueze/song/ijere-mmanwu",
                }
            ]
        }
        with (
            patch(
                "src.youtube._extract_for_source",
                new=self._extract(
                    {
                        "https://music.youtube.com/search?q=zzzzqqqq+no+such+song+anywhere+98765": unrelated
                    },
                    asked,
                ),
            ),
            pytest.raises(Exception, match="Could not find song"),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:zzzzqqqq no such song anywhere 98765",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        # The candidate was never resolved — only the ytsearch term and the music ask.
        assert asked == [
            "ytsearch:zzzzqqqq no such song anywhere 98765",
            "https://music.youtube.com/search?q=zzzzqqqq+no+such+song+anywhere+98765",
        ]

    @pytest.mark.parametrize(
        ("expected", "kept"),
        [
            (244, True),
            (244 + 10, True),
            (244 + 11, False),
            (244 - 11, False),
            (None, True),
        ],
        ids=["exact", "at-tolerance", "too-long", "too-short", "no-length-known"],
    )
    async def test_a_candidate_of_the_wrong_length_is_declined(
        self, mock_ctx: MagicMock, expected: Optional[int], kept: bool
    ) -> None:
        """Music search's flat entries carry no duration, so a Spotify ask's own
        length is checked once the candidate has resolved. One that runs far from
        it is a different recording, and the ask keeps the answer it earned."""
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,  # 244 s
        }
        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            ask = YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                expected_duration=expected,
                source_id="",
                collection_id="",
            )
            if kept:
                assert (await ask).title == "XVI"
            else:
                with pytest.raises(Exception, match="Couldn't find|Could not find"):
                    await ask

    async def test_a_link_that_finds_nothing_does_not_ask_music_search(
        self, mock_ctx: MagicMock
    ) -> None:
        """A link named one video. A second opinion on another corpus would play
        something the user did not ask for."""
        asked: list[str] = []
        with (
            patch("src.youtube._extract_for_source", new=self._extract({}, asked)),
            pytest.raises(Exception, match="Could not find song"),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "https://www.youtube.com/watch?v=gone1234567",
                query_source="link",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert asked == ["https://www.youtube.com/watch?v=gone1234567"]

    async def test_a_failing_fallback_raises_the_original_answer(
        self, mock_ctx: MagicMock
    ) -> None:
        """An age-restricted candidate raises yt-dlp's cookies boilerplate, which
        user_message shows verbatim for an `expected` error. The ask keeps the
        answer it earned."""
        asked: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            if search == self._MUSIC_URL:
                return self._MUSIC_RESULT
            if search.startswith("https://www.youtube.com/watch"):
                raise ExtractionError(
                    "ERROR: [youtube] kSAEcjWWuew: Sign in to confirm your age. "
                    "Use --cookies-from-browser",
                    expected=True,
                )
            return None

        with (
            patch("src.youtube._extract_for_source", new=extract),
            pytest.raises(Exception, match="Could not find song") as raised,
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert "cookies" not in str(raised.value)

    @pytest.mark.parametrize(
        ("raised", "must_not_leak"),
        [
            (
                ExtractionError(
                    "ERROR: [youtube:music:search_url] Sign in to confirm you're not "
                    "a bot. Use --cookies-from-browser",
                    expected=True,
                ),
                "cookies",
            ),
            (
                Exception(
                    "This link isn't from a site I can play: "
                    "https://music.youtube.com/search?q=xvi+akiaura"
                ),
                "music.youtube.com",
            ),
        ],
        ids=["expected-extraction-error", "unsupported-url"],
    )
    async def test_a_failing_music_ask_keeps_the_original_answer(
        self, mock_ctx: MagicMock, raised: Exception, must_not_leak: str
    ) -> None:
        """The music ask is a second extraction on an already-failing path, so it owns
        a way to replace the answer the ask earned: an `expected` ExtractionError
        reaches the user through user_message verbatim, and _extract_for_source's
        unsupported branch names the internal search URL. Neither may be what a user
        who typed a song name reads."""
        asked: list[str] = []

        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            if search == self._MUSIC_URL:
                raise raised
            return None

        with (
            patch("src.youtube._extract_for_source", new=extract),
            pytest.raises(Exception, match="Could not find song") as caught,
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert must_not_leak not in str(caught.value)
        # The candidate was never reached, so the ask ends on its own miss.
        assert asked == ["ytsearch:xvi akiaura", self._MUSIC_URL]

    async def test_the_span_names_the_music_kind(self, mock_ctx: MagicMock) -> None:
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        span = MagicMock()
        with (
            patch("src.youtube._extract_for_source", new=self._extract(answers, asked)),
            patch("src.youtube.trace.get_current_span", return_value=span),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        kinds = [
            c.args[1]
            for c in span.set_attribute.call_args_list
            if c.args and c.args[0] == "ytdl.search_kind"
        ]
        assert kinds[-1] == "music"

    @staticmethod
    def _attributes(span: MagicMock, name: str) -> list[Any]:
        return [
            c.args[1]
            for c in span.set_attribute.call_args_list
            if c.args and c.args[0] == name
        ]

    @pytest.mark.parametrize(
        "answers",
        [
            # The candidate is declined on length (a Spotify ask, 244 s vs 300 s).
            {
                _MUSIC_URL: _MUSIC_RESULT,
                "https://www.youtube.com/watch?v=kSAEcjWWuew": _FOUND,
            },
            # Music search offered nothing that passes the gate.
            {_MUSIC_URL: {"entries": []}},
        ],
        ids=["duration-declined", "no-candidate"],
    )
    async def test_a_fallback_that_finds_nothing_keeps_the_ladders_kind(
        self, mock_ctx: MagicMock, answers: dict[str, Any]
    ) -> None:
        """`ytdl.search_kind` names the rung that answered. A fallback that did not
        answer is recorded as an attempt, and the kind stays the ladder's."""
        span = MagicMock()
        with (
            patch("src.youtube._extract_for_source", new=self._extract(answers, [])),
            patch("src.youtube.trace.get_current_span", return_value=span),
            pytest.raises(Exception, match="Could not find song"),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input="xvi akiaura",
                expected_duration=300,
                source_id="",
                collection_id="",
            )

        assert self._attributes(span, "ytdl.search_kind")[-1] != "music"
        assert self._attributes(span, "ytdl.music_fallback") == [True]

    async def test_a_declined_music_answer_is_recorded_on_the_span(self) -> None:
        span = MagicMock()
        unrelated = {
            "entries": [
                {"ie_key": "Youtube", "id": "NHmXV8GXN4a", "title": "Unrelated"}
            ]
        }
        with (
            patch(
                "src.youtube._extract_for_source",
                new=self._extract({self._MUSIC_URL: unrelated}, []),
            ),
            patch("src.youtube.trace.get_current_span", return_value=span),
        ):
            assert await _ytmusic_candidate_url("ytsearch:xvi akiaura") is None

        assert self._attributes(span, "ytdl.music_no_match") == [True]

    @pytest.mark.parametrize(
        "result",
        [None, {"title": "a result with no entries"}, {"entries": None}],
        ids=["no-result", "no-entries-key", "null-entries"],
    )
    async def test_a_music_answer_holding_nothing_is_no_candidate(
        self, result: Optional[dict[str, Any]]
    ) -> None:
        with patch(
            "src.youtube._extract_for_source",
            new=self._extract({self._MUSIC_URL: result}, []),
        ):
            assert await _ytmusic_candidate_url("ytsearch:xvi akiaura") is None

    async def test_a_null_entry_is_skipped_not_fatal(self) -> None:
        """yt-dlp can emit a null entry; the track behind it is still the answer."""
        result = {
            "entries": [
                None,
                {
                    "ie_key": "Youtube",
                    "id": "kSAEcjWWuew",
                    "title": "XVI",
                    "artists": "akiaura",
                },
            ]
        }
        with patch(
            "src.youtube._extract_for_source",
            new=self._extract({self._MUSIC_URL: result}, []),
        ):
            got = await _ytmusic_candidate_url("ytsearch:xvi akiaura")
        assert got == "https://www.youtube.com/watch?v=kSAEcjWWuew"

    @pytest.mark.parametrize("search", ["ytsearch:", "ytsearch5:   ", "  "])
    async def test_an_empty_query_asks_nothing(self, search: str) -> None:
        """`music.youtube.com/search?q=` with nothing after it is not a question."""
        asked: list[str] = []
        with patch("src.youtube._extract_for_source", new=self._extract({}, asked)):
            assert await _ytmusic_candidate_url(search) is None
        assert asked == []

    async def test_an_empty_ladder_is_a_bug_not_a_miss(
        self, mock_ctx: MagicMock
    ) -> None:
        with (
            patch("src.youtube._search_terms", return_value=[]),
            pytest.raises(AssertionError, match="empty ladder"),
        ):
            await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input="xvi akiaura",
                source_id="",
                collection_id="",
            )

    @pytest.mark.parametrize(
        ("user_input", "needle"),
        [
            ("xvi akiaura", "xvi akiaura"),
            # A Spotify collection item carries its link, never the generated term.
            (
                "https://open.spotify.com/playlist/37i9dQZF1DX0XUsuxWHRQd",
                "https://open.spotify.com/playlist/37i9dQZF1DX0XUsuxWHRQd",
            ),
            (None, "ytsearch:xvi akiaura"),
        ],
        ids=["typed", "collection-link", "none-falls-back-to-the-ask"],
    )
    async def test_the_fallback_keeps_the_needle_remove_matches_on(
        self, mock_ctx: MagicMock, user_input: Optional[str], needle: str
    ) -> None:
        """The candidate resolves as a watch URL, which nobody typed: `-remove`
        matches `user_input`, so the queued song has to carry the ask's."""
        answers = {
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        with patch("src.youtube._extract_for_source", new=self._extract(answers, [])):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="search",
                **_ANALYTICS,
                user_input=user_input,
                source_id="",
                collection_id="",
            )

        assert result.webpage_url == "https://www.youtube.com/watch?v=kSAEcjWWuew"
        assert result.user_input == needle

    async def test_an_empty_flat_search_is_not_asked_again_processed(
        self, mock_ctx: MagicMock
    ) -> None:
        """An empty page is the search's whole answer, walled or genuine; the
        processed path would re-send the same search POST and get it again."""
        asked: list[str] = []
        answers = {
            'ytsearch:"GBAHS1600463"': {"entries": []},
            "ytsearch3:xvi akiaura": {"entries": []},
            self._MUSIC_URL: self._MUSIC_RESULT,
            "https://www.youtube.com/watch?v=kSAEcjWWuew": self._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:xvi akiaura",
                query_source="spotify",
                **_ANALYTICS,
                user_input="xvi akiaura",
                flat=True,
                isrc="GBAHS1600463",
                expected_duration=244,
                source_id="",
                collection_id="",
            )

        assert result.title == "XVI"
        assert asked == [
            'ytsearch:"GBAHS1600463"',
            "ytsearch3:xvi akiaura",
            self._MUSIC_URL,
            "https://www.youtube.com/watch?v=kSAEcjWWuew",
        ]


# Music search responses recorded live (InnerTube WEB_REMIX, hl=en, signed out),
# trimmed to the keys _music_search_entries reads. Keyed by ask, then "all" (no
# filter) or "songs" (the songs section).
_YTMUSIC: dict[str, dict[str, Any]] = json.loads(
    (pathlib.Path(__file__).parent / "data" / "ytmusic_search.json").read_bytes()
)["responses"]


def _music_entries(query: str, section: str = "all") -> list[Any]:
    return list(youtube._music_search_entries(_YTMUSIC[query][section]))


class TestMusicSearchParse:
    """yt-dlp's music-search parser keeps a row's first column and skips the
    top-result card; _music_search_entries reads InnerTube's response itself.
    See docs/ARCHITECTURE.md#reading-music-search."""

    def test_the_top_card_leads_with_its_artist_and_length(self) -> None:
        """For this ask the card held the C418 track, and the rows below it a fan
        edit that the title-only gate settled on."""
        first = _music_entries("minecraft sweden c418")[0]
        assert first == {
            "_type": "url",
            "ie_key": "Youtube",
            "id": "5w3rRFWzjcM",
            "url": "https://www.youtube.com/watch?v=5w3rRFWzjcM",
            "title": "Sweden",
            "artists": "C418",
            "music_kind": "song",
            "music_video_type": "ATV",
            "music_top": True,
            "duration": 216,
            "thumbnail": first["thumbnail"],
        }
        assert first["thumbnail"].startswith("https://")

    def test_yt_dlps_own_parse_of_the_same_response_drops_the_card(self) -> None:
        """What the reader is for, on the yt-dlp this build pins (upstream #15389).
        The day this fails, yt-dlp reads the card itself."""
        from yt_dlp.extractor.youtube import YoutubeMusicSearchURLIE

        sections = _YTMUSIC["minecraft sweden c418"]["all"]["contents"][
            "tabbedSearchResultsRenderer"
        ]["tabs"][0]["tabRenderer"]["content"]["sectionListRenderer"]["contents"]
        ie = YoutubeMusicSearchURLIE(MagicMock())
        theirs = [e["id"] for e in ie._extract_entries({"contents": sections}, [None])]
        assert "5w3rRFWzjcM" not in theirs
        assert "5w3rRFWzjcM" in [
            e["id"] for e in _music_entries("minecraft sweden c418")
        ]

    def test_a_songs_row_carries_its_artist_and_length(self) -> None:
        """A songs-section row has no kind label: its first segment is the artist."""
        first = _music_entries("Kendrick Lamar - Not Like Us", "songs")[0]
        assert (first["title"], first["artists"], first["duration"]) == (
            "Not Like Us",
            "Kendrick Lamar",
            275,
        )
        assert first["music_kind"] == "song"
        assert first["music_top"] is False

    def test_an_unfiltered_row_is_labelled_and_carries_no_length(self) -> None:
        kinds = {
            (e["id"], e["music_kind"], e.get("duration"))
            for e in _music_entries("Kendrick Lamar - Not Like Us")
        }
        assert ("phLb_SoPBlA", "song", None) in kinds
        assert ("nwKyt-3WbT0", "episode", None) in kinds
        # The card is the one row that carries its length.
        assert ("H58vbez_m4E", "video", 355) in kinds

    @pytest.mark.parametrize("query", sorted(_YTMUSIC))
    def test_only_videos_come_back_and_each_once(self, query: str) -> None:
        """Album, artist and playlist rows carry no playlistItemData; queued, one
        plays nothing."""
        for section in _YTMUSIC[query]:
            ids = [e["id"] for e in _music_entries(query, section)]
            assert ids
            assert all(len(video_id) == 11 for video_id in ids)
            assert len(ids) == len(set(ids))

    def test_a_card_repeated_as_a_row_is_kept_once_as_the_card(self) -> None:
        def row(video_id: str, title: str) -> dict[str, Any]:
            return {
                "musicResponsiveListItemRenderer": {
                    "playlistItemData": {"videoId": video_id},
                    "flexColumns": [
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": title}]}}},
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": "Song"}, {"text": " • "}, {"text": "Band"}]}}},
                    ],
                }
            }  # fmt: skip

        response = {
            "contents": {"tabbedSearchResultsRenderer": {"tabs": [{"tabRenderer": {"content": {"sectionListRenderer": {"contents": [
                {"musicCardShelfRenderer": {
                    "title": {"runs": [{"text": "Tune", "navigationEndpoint": {"watchEndpoint": {"videoId": "aaaaaaaaaaa"}}}]},
                    "subtitle": {"runs": [{"text": "Song"}, {"text": " • "}, {"text": "Band"}, {"text": " • "}, {"text": "1:02:05"}]},
                }},
                {"itemSectionRenderer": {"contents": [row("aaaaaaaaaaa", "Tune"), row("bbbbbbbbbbb", "Other")]}},
            ]}}}}]}}
        }  # fmt: skip
        entries: list[Any] = list(youtube._music_search_entries(response))
        assert [(e["id"], e["music_top"]) for e in entries] == [
            ("aaaaaaaaaaa", True),
            ("bbbbbbbbbbb", False),
        ]
        assert entries[0]["duration"] == 3725
        assert entries[1]["artists"] == "Band"
        assert "duration" not in entries[1]

    @pytest.mark.parametrize(
        "response",
        [
            None,
            {},
            {"contents": []},
            {"contents": {"tabbedSearchResultsRenderer": {"tabs": "not a list"}}},
            {"contents": {"tabbedSearchResultsRenderer": {"tabs": [{"tabRenderer": {"content": {"sectionListRenderer": {"contents": [{"itemSectionRenderer": {"contents": [{"musicResponsiveListItemRenderer": {"playlistItemData": {"videoId": "short"}}}, "junk"]}}]}}}}]}}},
        ],
        ids=["none", "empty", "wrong-type", "tabs-not-a-list", "bad-rows"],
    )  # fmt: skip
    def test_a_response_of_another_shape_yields_nothing(self, response: Any) -> None:
        assert list(youtube._music_search_entries(response)) == []

    @pytest.mark.parametrize(
        ("segment", "secs"),
        [
            ("3:36", 216),
            ("1:02:05", 3725),
            ("0:07", 7),
            ("1.3B plays", None),
            ("61", None),
        ],
    )
    def test_a_length_is_read_from_its_clock_segment(
        self, segment: str, secs: Optional[int]
    ) -> None:
        assert youtube._music_clock_secs(segment) == secs

    @pytest.mark.parametrize(
        ("url", "data"),
        [
            (
                "https://music.youtube.com/search?q=not+like+us",
                {"query": "not like us"},
            ),
            (
                "https://music.youtube.com/search?q=not+like+us&sp=EgWKAQIIAWoKEAoQAxAEEAkQBQ%3D%3D",
                {"query": "not like us", "params": youtube._MUSIC_SONGS_PARAMS},
            ),
        ],
        ids=["all", "songs"],
    )
    def test_the_request_is_yt_dlps_own_search_call(
        self, url: str, data: dict[str, str]
    ) -> None:
        ie = MagicMock()
        ie._extract_response.return_value = _YTMUSIC["Kendrick Lamar - Not Like Us"][
            "all"
        ]
        ydl = MagicMock()
        ydl.get_info_extractor.return_value = ie

        result = youtube._music_search(ydl, url)

        ydl.get_info_extractor.assert_called_once_with("YoutubeMusicSearchURL")
        ie.generate_api_headers.assert_called_once_with(
            ytcfg={}, default_client="web_music"
        )
        kwargs = ie._extract_response.call_args.kwargs
        assert kwargs["ep"] == "search"
        assert kwargs["default_client"] == "web_music"
        assert kwargs["query"] == data
        assert kwargs["headers"] is ie.generate_api_headers.return_value
        assert result.get("entries") == _music_entries("Kendrick Lamar - Not Like Us")

    def test_the_worker_runs_a_music_search_instead_of_extract_info(self) -> None:
        ydl = MagicMock()
        with (
            patch("src.youtube.youtube_dl.YoutubeDL", return_value=ydl),
            patch("src.youtube._music_search", return_value={"entries": []}) as search,
        ):
            got = _ytdlp_extract(
                ExtractRequest(
                    url="https://music.youtube.com/search?q=x",
                    opts=_YTDL_FLAT_SEARCH_OPTS,
                    music_search=True,
                )
            )
        assert got == {"entries": []}
        search.assert_called_once_with(ydl, "https://music.youtube.com/search?q=x")
        ydl.extract_info.assert_not_called()

    def test_a_music_search_failure_crosses_as_an_extraction_error(self) -> None:
        from yt_dlp.utils import ExtractorError

        ie = MagicMock()
        ie._extract_response.side_effect = ExtractorError(
            "Sign in to confirm you're not a bot", expected=True
        )
        ydl = MagicMock()
        ydl.get_info_extractor.return_value = ie
        with (
            patch("src.youtube.youtube_dl.YoutubeDL", return_value=ydl),
            pytest.raises(ExtractionError) as raised,
        ):
            _ytdlp_extract(
                ExtractRequest(
                    url="https://music.youtube.com/search?q=x",
                    opts=_YTDL_FLAT_SEARCH_OPTS,
                    music_search=True,
                )
            )
        assert raised.value.expected is True
        assert pickle.loads(pickle.dumps(raised.value)).expected is True

    def test_a_music_request_survives_the_trip_to_a_worker(self) -> None:
        request = ExtractRequest(
            url="https://music.youtube.com/search?q=x",
            opts=_YTDL_FLAT_SEARCH_OPTS,
            music_search=True,
        )
        assert pickle.loads(pickle.dumps(request)).music_search is True


class TestRelevanceGate:
    """Music search never answers with nothing, so its answer has to earn its
    place. See docs/ARCHITECTURE.md#the-relevance-gate."""

    @pytest.mark.parametrize(
        ("text", "tokens"),
        [
            ("Kendrick Lamar - Not Like Us", {"kendrick", "lamar", "like"}),
            # Scripts without spaces become character pairs.
            ("夜に駆ける", {"夜に", "に駆", "駆け", "ける"}),
            ("YOASOBI「夜に駆ける」", {"yoasobi", "夜に", "に駆", "駆け", "ける"}),
            ("愛", {"愛"}),
            # Half-width katakana and full-width Latin fold to one spelling.
            ("ﾖﾙ Ｆｕｌｌ ｗｉｄｔｈ", {"ヨル", "width"}),
            ("STRASSE straße", {"strasse"}),
            ("кино группа крови", {"кино", "группа", "крови"}),
            # The regex word class would end these at their vowel signs.
            ("कसरिया हिंदी", {"कसरिया", "हिंदी"}),
            # Two letters carry a match outside Latin; "날" alone does not.
            ("아이유 좋은 날", {"아이유", "좋은"}),
            ("u2 xvi", {"xvi"}),
            ("Drake's Head", {"drake", "head"}),
        ],
        ids=[
            "latin", "cjk-pairs", "mixed", "one-ideograph", "nfkc", "casefold",
            "cyrillic", "devanagari", "hangul", "latin-floor", "apostrophe",
        ],
    )  # fmt: skip
    def test_tokens(self, text: str, tokens: set[str]) -> None:
        assert youtube._match_tokens(text) == tokens

    @pytest.mark.parametrize(
        ("query", "title", "artists", "named", "corroborated", "wanted"),
        [
            # The research's misses: a title carries no artist, so the artist half
            # of the ask has to be read off the artist column.
            ("Kendrick Lamar - Not Like Us", "Not Like Us", "Kendrick Lamar",
             {"kendrick", "lamar"}, False, True),
            ("kesariya arijit singh", 'Kesariya (From "Brahmastra")', "Arijit Singh",
             {"arijit", "singh"}, False, True),
            ("Radiohead - Weird Fishes/Arpeggi", "Weird Fishes / Arpeggi", "Radiohead",
             {"radiohead"}, False, True),
            # The UGC clip that won instead names the artist, not the song.
            ("Kendrick Lamar - Not Like Us", "Steezy Kane raps Kendrick Lamar",
             "Steezy Kane", {"kendrick", "lamar"}, False, False),
            # The artist alone is not the song.
            ("kendrick lamar humble", "Not Like Us", "Kendrick Lamar",
             {"kendrick", "lamar"}, True, False),
            ("kendrick lamar", "Not Like Us", "Kendrick Lamar",
             {"kendrick", "lamar"}, True, False),
            # Another act's rendition carries none of the ask's artist.
            ("yoru ni kakeru yoasobi", "Yoru ni Kakeru 「夜に駆ける」", "MyReminiscence",
             {"yoasobi"}, False, False),
            # Script: the ask's own script matches; a romanised ask can only take
            # the corroborated pick by its artist.
            ("夜に駆ける", "夜に駆ける", "YOASOBI", set(), True, True),
            # An ask naming no artist has only its words, which any song sharing a
            # title with a tutorial carries: music search has to back the pick.
            ("how to tie a tie", "How To Tie A Tie", "Stellar Core", set(), False, False),
            ("how to tie a tie", "How To Tie A Tie", "Stellar Core", set(), True, True),
            # The ask's artist named only in an upload's title is not its credit.
            ("radiohead weird fishes", "Radiohead - Weird Fishes [OFFICIAL VIDEO]",
             "avalanchealonso", {"radiohead"}, True, False),
            ("夜に駆ける", "Yoru ni Kakeru VOSTFR", "fansub", set(), False, False),
            ("yoru ni kakeru yoasobi", "夜に駆ける", "YOASOBI", {"yoasobi"}, True, True),
            ("yoru ni kakeru yoasobi", "夜に駆ける", "YOASOBI", {"yoasobi"}, False, False),
            ("yoru ni kakeru yoasobi", "夜に駆ける", "Ayase", {"yoasobi"}, True, False),
            ("кино группа крови", "Группа крови", "Кино", {"кино"}, True, True),
            ("земфира искала", "ИСКАЛА", "Zemfira", {"земфира"}, True, False),
            # Words shared, but not enough of them for no artist named.
            ("kurzgesagt black holes", "Black Holes", "Aviators", set(), False, False),
            ("hbomberguy plagiarism and you", "Goodbye Horses - a song by Hbomberguy",
             "Samhainian", set(), True, False),
            ("joe rogan experience 2000", "Joe Rogan Experience #1493 - Steve Schirripa",
             "Jun 17, 2020", {"joe", "rogan"}, False, False),
            # Corroborated (the top card, or a matching length): half will do.
            ("minecraft sweden c418", "Sweden", "C418", {"c418"}, True, True),
            ("minecraft sweden c418", "Sweden", "C418", {"c418"}, False, False),
            # A rendition has to be named by both. Two of three song words would
            # carry a corroborated card; the missing one is the rendition asked for.
            ("the weeknd blinding lights remix", "Blinding Lights", "The Weeknd",
             {"weeknd"}, True, False),
            ("blinding lights remix", "Blinding Lights (Remix)", "The Weeknd & ROSALÍA",
             set(), True, True),
            ("tame impala let it happen", "Let It Happen (Live)", "Tame Impala",
             {"tame", "impala"}, True, False),
            ("zzzzqqqq no such song anywhere 98765", "ispiunauhezkipqq", "qqqq",
             set(), True, False),
        ],
        ids=[
            "artist-column", "artist-column-many", "slash-title", "ugc-names-artist",
            "artist-not-song", "only-artist", "other-act", "same-script",
            "no-artist-uncorroborated", "no-artist-corroborated", "artist-only-in-title",
            "other-script-ugc", "romanised-card", "romanised-row", "romanised-other-act",
            "cyrillic", "artist-other-script", "two-of-three-no-artist",
            "one-of-two-no-artist", "episode-of-the-wrong-show", "card-half",
            "row-needs-more", "remix-asked-not-given", "remix-both", "live-not-asked",
            "nonsense",
        ],
    )  # fmt: skip
    def test_the_gate(
        self,
        query: str,
        title: str,
        artists: str,
        named: set[str],
        corroborated: bool,
        wanted: bool,
    ) -> None:
        assert (
            _music_candidate_matches(
                query,
                title,
                artists,
                ask_artists=frozenset(named),
                corroborated=corroborated,
            )
            is wanted
        )

    @pytest.mark.parametrize(
        ("query", "section", "exclude", "expected_duration", "picked"),
        [
            ("minecraft sweden c418", "all", (), None, "5w3rRFWzjcM"),
            ("Kendrick Lamar - Not Like Us", "all", (), None, "H58vbez_m4E"),
            # The card runs 355 s: a Spotify ask of 275 s takes the art track.
            ("Kendrick Lamar - Not Like Us", "all", (), 275, "phLb_SoPBlA"),
            ("Kendrick Lamar - Not Like Us", "songs", (), 275, "phLb_SoPBlA"),
            ("yoru ni kakeru yoasobi", "all", (), None, "by4SYYWlhEs"),
            ("夜に駆ける", "all", (), None, "x8VYWazR5mE"),
            # The card is the age-restricted video that sent the ask here.
            ("夜に駆ける", "all", ("x8VYWazR5mE",), None, "by4SYYWlhEs"),
            ("kesariya arijit singh", "all", (), None, "NJAv_7lHUIU"),
            ("just your doll snow strippers", "all", (), None, "qduZx7rhYlI"),
            ("Radiohead - Weird Fishes/Arpeggi", "all", (), None, "LUjGtyYEi90"),
            ("xvi akiaura", "all", (), None, "vBdcvv4ecbU"),
            ("кино группа крови", "all", (), None, "xtxjm7ciwmc"),
            ("zzzzqqqq no such song anywhere 98765", "all", (), None, None),
            ("the zzzqqq nonexistent track 999", "all", (), None, None),
            ("kendrick lamar some song that does not exist", "all", (), None, None),
            ("joe rogan experience 2000", "all", (), None, None),
            ("hbomberguy plagiarism and you", "all", (), None, None),
            ("kurzgesagt black holes", "all", (), None, None),
            # Non-music asks: every word is in some song's title, and nothing
            # music search ranks backs the song.
            ("how to tie a tie", "all", (), None, None),
            ("lofi 1 hour", "all", (), None, None),
            ("coffin dance meme", "all", (), None, None),
            ("markiplier fnaf 1", "all", (), None, None),
            ("ocarina of time full soundtrack", "all", (), None, None),
            # ...and the ones it does back: the card's live cut is a rendition the
            # ask did not name, and the card's artist backs the studio row.
            ("bohemian rhapsody", "all", (), None, "BSTsnWoslP4"),
            ("hotel california", "all", (), None, "BciS5krYL80"),
            # A podcast is credited to its show, which the ask names.
            ("lex fridman podcast elon musk", "all", (), None, "JN3KPFbWCy8"),
        ],
    )
    def test_the_pick_over_a_recorded_answer(
        self,
        query: str,
        section: str,
        exclude: tuple[str, ...],
        expected_duration: Optional[int],
        picked: Optional[str],
    ) -> None:
        got = youtube._music_pick(
            query,
            _music_entries(query, section),
            exclude=frozenset(exclude),
            expected_duration=expected_duration,
        )
        assert (got.get("id") if got is not None else None) == picked

    def test_an_artist_word_is_one_the_answer_names_as_an_artist(self) -> None:
        """ "yoasobi" is the whole name of an act the answer credits, so a cover by
        someone else is a rendition even though it shares the song's words."""
        entries: list[Any] = [
            {"ie_key": "Youtube", "id": "cover123456", "title": "Yoru ni Kakeru",
             "artists": "MyReminiscence", "music_top": True},
            {"ie_key": "Youtube", "id": "orig1234567", "title": "Racing Into The Night",
             "artists": "YOASOBI"},
        ]  # fmt: skip
        assert youtube._music_pick("yoru ni kakeru yoasobi", entries) is None
        # Nothing credits YOASOBI: an ask naming no artist, backed by the card.
        assert youtube._music_pick("yoru ni kakeru", entries[:1]) is not None

    def test_an_artist_is_named_only_by_its_whole_name(self) -> None:
        """An ask's word that is one word of a credit does not make the ask that
        act's: read so, "tie" would be an artist word here, the slip-knot track
        credited to it, and "how" the whole song."""
        entries: list[Any] = [
            {"ie_key": "Youtube", "id": "knot1234567",
             "title": "How To Tie A Slip Knot (Intro)", "artists": "Tie Fighter"},
        ]  # fmt: skip
        assert youtube._music_pick("how to tie a tie", entries) is None
        # A credit naming several acts: each is a whole name of its own.
        many: list[Any] = [
            {"ie_key": "Youtube", "id": "xvi12345678", "title": "XVI",
             "artists": "akiaura, LONOWN & DJ Pointless"},
        ]  # fmt: skip
        assert youtube._music_pick("xvi akiaura", many) is not None

    def test_an_episode_is_credited_to_its_show(self) -> None:
        episode = next(
            e
            for e in _music_entries("lex fridman podcast elon musk")
            if e["id"] == "JN3KPFbWCy8"
        )
        assert episode["music_kind"] == "episode"
        assert episode["artists"] == "Lex Fridman Podcast"


class TestAgeRestrictedSearch:
    """A search whose top hit asks a signed-out client to confirm its age fails the
    processed search outright. Music search answers the ask instead, skipping that
    video. See docs/ARCHITECTURE.md#an-age-restricted-top-hit."""

    _ASK = "ytsearch:夜に駆ける"
    _MUSIC_URL = "https://music.youtube.com/search?q=%E5%A4%9C%E3%81%AB%E9%A7%86%E3%81%91%E3%82%8B"
    _ATV = "https://www.youtube.com/watch?v=by4SYYWlhEs"
    _FOUND = {
        "webpage_url": _ATV,
        "title": "夜に駆ける",
        "url": "https://cdn/atv",
        "duration": 261,
        "uploader": "YOASOBI",
    }

    @staticmethod
    def _age_error(video_id: str = "x8VYWazR5mE") -> ExtractionError:
        return ExtractionError(
            f"ERROR: [youtube] {video_id}: Sign in to confirm your age. Use "
            "--cookies-from-browser or --cookies for the authentication.",
            original_type="DownloadError",
            expected=True,
            video_id=video_id,
            age_restricted=True,
        )

    def _extract(self, answers: dict[str, Any], asked: list[str]) -> Callable[..., Any]:
        async def extract(_key: Any, request: Any, search: str, **_kw: Any) -> Any:
            asked.append(search)
            answer = answers.get(search)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return extract

    def _answers(self, **over: Any) -> dict[str, Any]:
        return {
            self._ASK: self._age_error(),
            self._MUSIC_URL: {"entries": _music_entries("夜に駆ける")},
            self._ATV: self._FOUND,
        } | over

    def test_yt_dlps_age_wall_is_classified_in_the_worker(self) -> None:
        import sys

        from yt_dlp.utils import ExtractorError

        try:
            raise ExtractorError(
                "Sign in to confirm your age. This video may be inappropriate for "
                "some users.",
                video_id="x8VYWazR5mE",
                expected=True,
            )
        except ExtractorError:
            wrapped = DownloadError(
                "ERROR: [youtube] x8VYWazR5mE: Sign in to confirm your age. Use "
                "--cookies-from-browser or --cookies for the authentication.",
                sys.exc_info(),  # pyright: ignore[reportArgumentType]
            )
        err = youtube._classify_ytdlp_error(wrapped)
        assert err.age_restricted is True
        assert err.video_id == "x8VYWazR5mE"
        back = pickle.loads(pickle.dumps(err))
        assert back.age_restricted is True

    @pytest.mark.parametrize(
        "message",
        [
            "ERROR: [youtube] v1: Video unavailable",
            "ERROR: [youtube] v1: Sign in to confirm you're not a bot",
            "ERROR: [youtube] v1: Private video. Sign in if you've been granted access",
        ],
    )
    def test_other_failures_are_not_age_walls(self, message: str) -> None:
        assert (
            youtube._classify_ytdlp_error(DownloadError(message)).age_restricted
            is False
        )

    async def test_music_search_answers_and_skips_the_restricted_video(
        self, mock_ctx: MagicMock
    ) -> None:
        """The recorded answer's top card IS the restricted music video, so the pick
        has to step past it to the art track."""
        asked: list[str] = []
        span = MagicMock()
        with (
            patch(
                "src.youtube._extract_for_source",
                new=self._extract(self._answers(), asked),
            ),
            patch("src.youtube.trace.get_current_span", return_value=span),
        ):
            got = await YTDL.yt_source(
                mock_ctx.author, self._ASK, query_source="search", **_ANALYTICS,
                user_input="夜に駆ける", source_id="", collection_id="",
            )  # fmt: skip

        assert got.webpage_url == self._ATV
        assert got.user_input == "夜に駆ける"
        assert asked == [self._ASK, self._MUSIC_URL, self._ATV]
        attributes = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert attributes["ytdl.music_fallback_trigger"] == "age_restricted"
        assert attributes["ytdl.search_kind"] == "music"

    async def test_the_answer_is_cached_under_the_ask_and_marked(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        with patch(
            "src.youtube._extract_for_source", new=self._extract(self._answers(), [])
        ):
            await YTDL.yt_source(
                mock_ctx.author, self._ASK, query_source="search", **_ANALYTICS,
                user_input=None, redis=fake_redis, source_id="", collection_id="",
            )  # fmt: skip
            await _settle_stream_warms()
        raw = await fake_redis.get(_source_cache_key(self._ASK))
        assert raw is not None
        stored = json.loads(raw)
        assert stored["webpage_url"] == self._ATV
        assert stored["via"] == "music"

    async def test_a_declined_answer_says_age_restricted_without_cookie_advice(
        self, mock_ctx: MagicMock
    ) -> None:
        answers = self._answers(**{self._MUSIC_URL: {"entries": []}})
        with (
            patch("src.youtube._extract_for_source", new=self._extract(answers, [])),
            pytest.raises(ExtractionError) as raised,
        ):
            await YTDL.yt_source(
                mock_ctx.author, self._ASK, query_source="search", **_ANALYTICS,
                user_input=None, source_id="", collection_id="",
            )  # fmt: skip
        err = raised.value
        assert err.age_restricted is True
        assert err.video_id == "x8VYWazR5mE"
        assert "age-restricted" in err.user_message
        assert "cookies" not in err.user_message

    async def test_a_link_to_a_restricted_video_fails_as_it_always_has(
        self, mock_ctx: MagicMock
    ) -> None:
        link = "https://www.youtube.com/watch?v=x8VYWazR5mE"
        asked: list[str] = []
        with (
            patch(
                "src.youtube._extract_for_source",
                new=self._extract({link: self._age_error()}, asked),
            ),
            pytest.raises(ExtractionError, match="cookies"),
        ):
            await YTDL.yt_source(
                mock_ctx.author, link, query_source="youtube.com", **_ANALYTICS,
                user_input=None, source_id="", collection_id="",
            )  # fmt: skip
        assert asked == [link]

    async def test_any_other_extraction_failure_is_not_a_miss(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []
        broken = ExtractionError(
            "ERROR: [youtube] v1: Video unavailable", expected=True
        )
        with (
            patch(
                "src.youtube._extract_for_source",
                new=self._extract(self._answers(**{self._ASK: broken}), asked),
            ),
            pytest.raises(ExtractionError) as raised,
        ):
            await YTDL.yt_source(
                mock_ctx.author, self._ASK, query_source="search", **_ANALYTICS,
                user_input=None, source_id="", collection_id="",
            )  # fmt: skip
        assert raised.value is broken
        assert asked == [self._ASK]

    async def test_a_restricted_isrc_hit_falls_through_to_the_title(
        self, mock_ctx: MagicMock
    ) -> None:
        asked: list[str] = []
        answers = {
            'ytsearch:"JPU902000123"': self._age_error(),
            self._ASK: {"entries": [self._FOUND]},
        }
        with patch(
            "src.youtube._extract_for_source", new=self._extract(answers, asked)
        ):
            got = await YTDL.yt_source(
                mock_ctx.author, self._ASK, query_source="spotify", **_ANALYTICS,
                user_input=None, isrc="JPU902000123", source_id="", collection_id="",
            )  # fmt: skip
        assert got.webpage_url == self._ATV
        assert asked == ['ytsearch:"JPU902000123"', self._ASK]


class TestAgeRescueAtStreamTime:
    """A flat resolve makes no player call, so a restricted top hit queues and fails
    at its stream extraction. The ask is re-answered by music search there."""

    _ATV = "https://www.youtube.com/watch?v=by4SYYWlhEs"
    _OMV = "https://www.youtube.com/watch?v=x8VYWazR5mE"

    def _queued(self, mock_ctx: MagicMock, **over: Any) -> QueueObject:
        return replace(
            QueueObject(
                webpage_url=self._OMV,
                title="YOASOBI「夜に駆ける」 Official Music Video",
                requester=mock_ctx.author,
                user_input="夜に駆ける",
                query_source="search",
                duration=276,
                ts=30,
                queued_at=1752529000.5,
                queue_position=3,
            ),
            **over,
        )

    def _answers(self) -> dict[str, Any]:
        return {
            TestAgeRestrictedSearch._MUSIC_URL: {
                "entries": _music_entries("夜に駆ける")
            },
            self._ATV: TestAgeRestrictedSearch._FOUND,
        }

    async def test_a_typed_search_is_re_pointed_at_music_searchs_answer(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        key = _source_cache_key("ytsearch:夜に駆ける")
        await fake_redis.set(
            key, wire.dumps({"webpage_url": self._OMV, "title": "OMV"})
        )
        asked: list[str] = []
        queued = self._queued(mock_ctx)
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(self._answers(), asked),
        ):
            got = await YTDL.rescue_age_restricted(
                queued, TestAgeRestrictedSearch._age_error(), fake_redis
            )
            await _settle_stream_warms()

        assert got is not None
        assert (got.webpage_url, got.title, got.duration) == (
            self._ATV,
            "夜に駆ける",
            261,
        )
        # Everything about the ask stays: -remove's needle, the offset, analytics.
        display = {"webpage_url", "title", "duration", "uploader", "thumbnail"}
        for field in dataclass_fields(QueueObject):
            if field.name not in display:
                assert getattr(got, field.name) == getattr(queued, field.name), (
                    field.name
                )
        assert asked == [TestAgeRestrictedSearch._MUSIC_URL, self._ATV]
        raw = await fake_redis.get(key)
        assert raw is not None
        assert json.loads(raw)["webpage_url"] == self._ATV
        assert json.loads(raw)["via"] == "music"

    @pytest.mark.parametrize(
        "user_input",
        [
            "https://www.youtube.com/watch?v=x8VYWazR5mE",
            "https://open.spotify.com/track/3QFInJAm9eyaho5vBzxInN",
            None,
        ],
        ids=["link", "spotify-link", "no-ask"],
    )
    async def test_only_a_typed_search_is_re_asked(
        self, mock_ctx: MagicMock, user_input: Optional[str]
    ) -> None:
        asked: list[str] = []
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(self._answers(), asked),
        ):
            got = await YTDL.rescue_age_restricted(
                self._queued(mock_ctx, user_input=user_input),
                TestAgeRestrictedSearch._age_error(),
                None,
            )
        assert got is None
        assert asked == []

    @pytest.mark.parametrize(
        "error",
        [
            ExtractionError("ERROR: [youtube] v: Video unavailable", expected=True),
            RuntimeError("YouTube refused the audio stream"),
        ],
        ids=["unavailable", "not-an-extraction-error"],
    )
    async def test_only_an_age_wall_is_rescued(
        self, mock_ctx: MagicMock, error: BaseException
    ) -> None:
        asked: list[str] = []
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(self._answers(), asked),
        ):
            assert (
                await YTDL.rescue_age_restricted(self._queued(mock_ctx), error, None)
                is None
            )
        assert asked == []

    async def test_a_declined_answer_rescues_nothing(self, mock_ctx: MagicMock) -> None:
        answers = {TestAgeRestrictedSearch._MUSIC_URL: {"entries": []}}
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(answers, []),
        ):
            got = await YTDL.rescue_age_restricted(
                self._queued(mock_ctx), TestAgeRestrictedSearch._age_error(), None
            )
        assert got is None

    async def test_the_restricted_video_is_never_the_answer(
        self, mock_ctx: MagicMock
    ) -> None:
        """Music search ranks that very video first; without the exclusion the
        rescue re-points the song at what just failed."""
        asked: list[str] = []
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(self._answers(), asked),
        ):
            got = await YTDL.rescue_age_restricted(
                self._queued(mock_ctx),
                # No id on the error: the queued item's own URL names the video.
                ExtractionError("Sign in to confirm your age", age_restricted=True),
                None,
            )
        assert got is not None
        assert got.webpage_url == self._ATV

    async def test_the_enqueue_warm_hands_back_the_rescued_item(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        queued = self._queued(mock_ctx)
        rescued = replace(queued, webpage_url=self._ATV, title="夜に駆ける")
        with (
            patch(
                "src.youtube._ytdlp_extract",
                side_effect=TestAgeRestrictedSearch._age_error(),
            ),
            patch.object(
                YTDL, "rescue_age_restricted", AsyncMock(return_value=rescued)
            ) as rescue,
        ):
            assert await YTDL.prefetch_stream(queued, redis=fake_redis) is rescued
        assert rescue.await_args is not None
        assert rescue.await_args.args[0] is queued

    async def test_an_unrescued_warm_still_reports_not_warmed(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        with (
            patch(
                "src.youtube._ytdlp_extract",
                side_effect=TestAgeRestrictedSearch._age_error(),
            ),
            patch.object(YTDL, "rescue_age_restricted", AsyncMock(return_value=None)),
        ):
            assert (
                await YTDL.prefetch_stream(self._queued(mock_ctx), redis=fake_redis)
                is None
            )

    async def test_the_song_plays_as_the_rescued_item(
        self, mock_ctx: MagicMock
    ) -> None:
        queued = self._queued(mock_ctx)
        rescued = replace(queued, webpage_url=self._ATV, title="夜に駆ける")

        def extract(req: ExtractRequest) -> Any:
            if req.url == self._OMV:
                raise TestAgeRestrictedSearch._age_error()
            return _fake_ytdl_data(webpage_url=self._ATV, title="夜に駆ける")

        channel = AsyncMock(spec=discord.TextChannel)
        with (
            patch("src.youtube._ytdlp_extract", side_effect=extract),
            patch.object(
                YTDL, "rescue_age_restricted", AsyncMock(return_value=rescued)
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(queued, channel)
        assert song.queued is rescued
        assert song.queued.ts == 30

    async def test_an_unrescued_stream_fails_as_it_always_has(
        self, mock_ctx: MagicMock
    ) -> None:
        channel = AsyncMock(spec=discord.TextChannel)
        with (
            patch(
                "src.youtube._ytdlp_extract",
                side_effect=TestAgeRestrictedSearch._age_error(),
            ),
            patch.object(YTDL, "rescue_age_restricted", AsyncMock(return_value=None)),
            pytest.raises(ExtractionError, match="confirm your age"),
        ):
            await YTDL.yt_stream(self._queued(mock_ctx), channel)


class TestSpotifyAgeRescue:
    """A Spotify track's `user_input` is its link (or its collection's), which
    cannot rebuild the search it resolved through, so the item carries that
    search as `resolved_from`, and the rescue re-asks it."""

    _TERM = "夜に駆ける YOASOBI"
    _ISRC = "JPP301900716"
    _OMV = "https://www.youtube.com/watch?v=x8VYWazR5mE"
    _ATV = "https://www.youtube.com/watch?v=by4SYYWlhEs"
    _MUSIC_URL = (
        "https://music.youtube.com/search?q="
        "%E5%A4%9C%E3%81%AB%E9%A7%86%E3%81%91%E3%82%8B+YOASOBI"
    )
    _FLAT = {
        "entries": [
            {"id": "x8VYWazR5mE", "title": "YOASOBI「夜に駆ける」 Official Music Video",
             "duration": 276, "uploader": "Ayase / YOASOBI"},
        ]
    }  # fmt: skip

    @pytest.mark.parametrize("flat", [True, False], ids=["tail", "full"])
    async def test_a_spotify_ask_resolves_carrying_its_search(
        self, mock_ctx: MagicMock, flat: bool
    ) -> None:
        answers = {
            f'ytsearch:"{self._ISRC}"': self._FLAT if flat else {"entries": []},
            f"ytsearch3:{self._TERM}": self._FLAT,
            self._TERM: TestAgeRestrictedSearch._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(answers, []),
        ):
            got = await YTDL.yt_source(
                mock_ctx.author, self._TERM, query_source="open.spotify.com",
                **_ANALYTICS, user_input="https://open.spotify.com/track/abc",
                flat=flat, isrc=self._ISRC, expected_duration=258, source_id="", collection_id="",
            )  # fmt: skip
        assert got.resolved_from == SearchAsk(
            term=self._TERM, isrc=self._ISRC, secs=258
        )

    async def test_a_music_answer_carries_it_too(self, mock_ctx: MagicMock) -> None:
        answers = {
            f'ytsearch:"{self._ISRC}"': {"entries": []},
            self._TERM: {"entries": []},
            self._MUSIC_URL: {"entries": _music_entries("夜に駆ける")},
            self._ATV: TestAgeRestrictedSearch._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(answers, []),
        ):
            got = await YTDL.yt_source(
                mock_ctx.author, self._TERM, query_source="open.spotify.com",
                **_ANALYTICS, user_input=None, isrc=self._ISRC,
                expected_duration=258, source_id="", collection_id="",
            )  # fmt: skip
        assert got.webpage_url == self._ATV
        assert got.resolved_from is not None

    @pytest.mark.parametrize(
        "search", ["ytsearch:夜に駆ける", "https://www.youtube.com/watch?v=by4SYYWlhEs"]
    )
    async def test_a_typed_search_or_link_carries_none(
        self, mock_ctx: MagicMock, search: str
    ) -> None:
        """A typed search rebuilds from `user_input`; a link is the video."""
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(
                {search: TestAgeRestrictedSearch._FOUND}, []
            ),
        ):
            got = await YTDL.yt_source(
                mock_ctx.author, search, query_source="search", **_ANALYTICS,
                user_input=search, source_id="", collection_id="",
            )  # fmt: skip
        assert got.resolved_from is None

    @pytest.mark.parametrize(
        ("isrc", "keys"),
        [
            # The ISRC term leads both ladders: one key to overwrite.
            ("JPP301900716", ['ytsearch:"JPP301900716"']),
            # No ISRC: the TAIL ladder's widened term and the dequeue's plain one.
            (None, ["ytsearch3:夜に駆ける YOASOBI", "夜に駆ける YOASOBI"]),
        ],
        ids=["isrc", "no-isrc"],
    )
    async def test_a_spotify_item_is_re_asked_by_its_search(
        self,
        mock_ctx: MagicMock,
        fake_redis: Redis,
        isrc: Optional[str],
        keys: list[str],
    ) -> None:
        for key in keys:
            await fake_redis.set(
                _source_cache_key(key), wire.dumps({"webpage_url": self._OMV})
            )
        queued = QueueObject(
            webpage_url=self._OMV,
            title="YOASOBI「夜に駆ける」 Official Music Video",
            requester=mock_ctx.author,
            user_input="https://open.spotify.com/track/abc",
            query_source="open.spotify.com",
            resolved_from=SearchAsk(term=self._TERM, isrc=isrc, secs=258),
        )
        asked: list[str] = []
        answers = {
            self._MUSIC_URL: {"entries": _music_entries("夜に駆ける")},
            self._ATV: TestAgeRestrictedSearch._FOUND,
        }
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(answers, asked),
        ):
            got = await YTDL.rescue_age_restricted(
                queued, TestAgeRestrictedSearch._age_error(), fake_redis
            )
            await _settle_stream_warms()

        assert got is not None
        assert got.webpage_url == self._ATV
        assert got.user_input == "https://open.spotify.com/track/abc"
        assert got.resolved_from == queued.resolved_from
        assert asked == [self._MUSIC_URL, self._ATV]
        for key in keys:
            raw = await fake_redis.get(_source_cache_key(key))
            assert raw is not None
            assert json.loads(raw)["webpage_url"] == self._ATV

    async def test_the_re_ask_holds_the_pick_to_the_asks_length(
        self, mock_ctx: MagicMock
    ) -> None:
        """Spotify's length rides `resolved_from`: an answer too far from it is
        declined, as it would be on the ask's own resolve."""
        queued = QueueObject(
            webpage_url=self._OMV,
            title="OMV",
            requester=mock_ctx.author,
            user_input="https://open.spotify.com/track/abc",
            resolved_from=SearchAsk(term=self._TERM, secs=120),
        )
        answers = {
            self._MUSIC_URL: {"entries": _music_entries("夜に駆ける")},
            self._ATV: TestAgeRestrictedSearch._FOUND,  # 261 s
        }
        with patch(
            "src.youtube._extract_for_source",
            new=TestAgeRestrictedSearch()._extract(answers, []),
        ):
            got = await YTDL.rescue_age_restricted(
                queued, TestAgeRestrictedSearch._age_error(), None
            )
        assert got is None


class TestYTSourceUnifiedExtraction:
    """The unified single-extraction play path: one stream-opts yt-dlp call
    populates both the ytdl:source and ytdl:stream
    caches, making queue_put's prefetch_stream a cache-hit no-op instead of a
    second YouTube extraction."""

    async def test_always_extracts_with_process_true(self, mock_ctx: MagicMock) -> None:
        """process=True is hardcoded — the process=True trap. Direct URLs used to flow with
        process=False, and an unprocessed extract_info performs no format selection,
        so data["url"] would be absent and the stream-cache write would silently
        never happen for direct-URL plays."""
        fake_data = _fake_ytdl_data()
        with patch(
            "src.youtube._ytdlp_extract", return_value=fake_data
        ) as mock_extract:
            await YTDL.yt_source(
                mock_ctx.author,
                "https://yt.com/watch?v=direct",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        req = mock_extract.call_args[0][0]
        assert req.opts is _YTDL_STREAM_SEARCH_OPTS
        assert req.process is True

    async def test_the_inflight_key_names_the_request_profile(
        self, mock_ctx: MagicMock
    ) -> None:
        """yt_source single-flights under the cache key PLUS its profile. Keyed by the
        cache key alone, a flat caller of the same query would join this job and read
        `url` — the CDN stream URL on a processed result — as the watch page."""
        from src.youtube import _INFLIGHT_EXTRACTS

        seen: list[str] = []

        async def _record(_request: Any) -> Any:
            seen.extend(_INFLIGHT_EXTRACTS)
            return _fake_ytdl_data()

        with patch("src.youtube._run_extract", new=_record):
            await YTDL.yt_source(
                mock_ctx.author,
                "some song",
                query_source="ytsearch",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert seen == ["ytdl:source:some song|full"]

    async def test_fresh_extraction_writes_both_caches(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """One cold yt_source call must leave both a ytdl:source and a ytdl:stream
        entry behind — the absence of the stream key means the second extraction
        is back."""
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=uni1")
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            await YTDL.yt_source(
                mock_ctx.author,
                "unified search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        # The source entry is written on the reply path; the stream entry lands
        # behind it, which is the point of not awaiting the probe.
        source_entry = await fake_redis.get("ytdl:source:unified search")
        assert await fake_redis.get("ytdl:stream:https://yt.com/v=uni1") is None
        await _settle_stream_warms()
        stream_entry = await fake_redis.get("ytdl:stream:https://yt.com/v=uni1")
        assert source_entry is not None
        assert stream_entry is not None
        cached = json.loads(stream_entry)
        assert cached["url"] == fake_data["url"]
        assert cached["title"] == "Test Song"

    @pytest.mark.parametrize("flat", [False, True], ids=["full", "flat"])
    async def test_a_search_with_no_video_is_refused_and_not_cached(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, flat: bool
    ) -> None:
        """A search whose extraction holds no video hands back its wrapper, whose
        webpage_url is the `ytsearch:` string. Cached as a song, every play of it
        fails for 24h and blames YouTube's stream (seen live)."""
        wrapper = {
            "_type": "playlist",
            "webpage_url": "ytsearch:Fantasy Snow Strippers",
            "title": "Fantasy Snow Strippers",
            "entries": [],
        }
        with patch("src.youtube._ytdlp_extract", return_value=wrapper):
            with pytest.raises(youtube.ExtractionError) as excinfo:
                await YTDL.yt_source(
                    mock_ctx.author,
                    "ytsearch:Fantasy Snow Strippers",
                    redis=fake_redis,
                    query_source="youtube.com",
                    **_ANALYTICS,
                    user_input=None,
                    flat=flat,
                    source_id="",
                    collection_id="",
                )

        assert "playable" in excinfo.value.user_message
        assert await fake_redis.keys("ytdl:source:*") == []
        await _settle_stream_warms()
        assert await fake_redis.keys("ytdl:stream:*") == []

    def test_a_wrapper_with_no_video_has_no_first_entry(self) -> None:
        """Every caller reads None as "nothing usable"; the wrapper itself would be
        a song whose page URL is the search string."""
        wrapper: Any = {
            "webpage_url": "ytsearch:x",
            "entries": [None, {"_type": "playlist"}],
        }
        assert youtube._first_video_entry(wrapper) is None
        video: Any = {"webpage_url": "https://www.youtube.com/watch?v=a"}
        assert youtube._first_video_entry(video) is video

    async def test_an_entry_without_a_page_url_is_refused(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        fake_data = _fake_ytdl_data(webpage_url="ytsearch:odd")
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            with pytest.raises(youtube.ExtractionError):
                await YTDL.yt_source(
                    mock_ctx.author,
                    "odd",
                    redis=fake_redis,
                    query_source="youtube.com",
                    **_ANALYTICS,
                    user_input=None,
                    source_id="",
                    collection_id="",
                )
        assert await fake_redis.keys("ytdl:source:*") == []

    async def test_stream_cache_hit_for_prefetch_after_yt_source(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """prefetch_stream must not re-extract a song yt_source just resolved: the
        unified extraction makes the enqueue-time prefetch one Redis GET."""
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=uni2")
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "prefetch noop search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            await YTDL.prefetch_stream(qobj, redis=fake_redis)
        mock_extract.assert_not_called()

    async def test_dead_probe_skips_stream_cache_but_returns_qobj(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A failed probe never fails yt_source: the song enqueues on identity
        alone (source cache written), and dequeue-time re-extraction handles the
        stream — exactly the pre-unification behavior."""
        playable_urls.return_value = StreamProbe.DEAD
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=uni3")
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "dead probe search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert isinstance(result, QueueObject)
        assert result.webpage_url == "https://yt.com/v=uni3"
        await _settle_stream_warms()
        assert await fake_redis.get("ytdl:source:dead probe search") is not None
        assert await fake_redis.get("ytdl:stream:https://yt.com/v=uni3") is None

    async def test_uncacheable_url_skips_stream_cache(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A stream URL with no usable expiry (e.g. SoundCloud) is not worth caching —
        _probe_and_cache skips the playability probe entirely (it would be an awaited
        network round on the -play path only for _cache_stream to decline the write)
        and yt_source degrades gracefully, no special-casing."""
        fake_data = _fake_ytdl_data(
            url="https://cf-media.sndcdn.com/abc.128.mp3",
            webpage_url="https://soundcloud.com/artist/track",
        )
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "https://soundcloud.com/artist/track",
                redis=fake_redis,
                query_source="soundcloud.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        assert isinstance(result, QueueObject)
        assert (
            await fake_redis.get("ytdl:stream:https://soundcloud.com/artist/track")
            is None
        )
        playable_urls.assert_not_awaited()

    async def test_no_probe_without_redis(
        self, mock_ctx: MagicMock, playable_urls: AsyncMock
    ) -> None:
        """Without Redis there is nothing to cache — the probe's network GET must
        be skipped entirely."""
        fake_data = _fake_ytdl_data()
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            await YTDL.yt_source(
                mock_ctx.author,
                "no redis search",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        playable_urls.assert_not_awaited()

    async def test_fresh_extraction_populates_full_metadata(
        self, mock_ctx: MagicMock
    ) -> None:
        """The unified extraction is a full one — duration/uploader/thumbnail come
        back on the first call, no prefetch enrichment needed."""
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=uni4")
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            result = await YTDL.yt_source(
                mock_ctx.author,
                "metadata search",
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )
        assert result.duration == 180
        assert result.uploader == "Test Channel"
        assert result.thumbnail == "https://img.yt.com/test.jpg"


class TestYTStreamRuntimeError:
    async def test_raises_when_extract_returns_none(self, mock_ctx: MagicMock) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=none",
            title="None Song",
            requester=mock_ctx.author,
        )
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        with patch("src.youtube._ytdlp_extract", return_value=None):
            with pytest.raises(RuntimeError, match="Could not extract stream data"):
                await YTDL.yt_stream(qobj, channel)


class TestYTStream:
    async def test_yt_stream_returns_ytdl_instance(self, mock_ctx: MagicMock) -> None:
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            result = await YTDL.yt_stream(qobj, channel)

        assert isinstance(result, YTDL)
        assert result.title == "Test Song"

    async def test_yt_stream_appends_volume_filter_when_not_default(
        self, mock_ctx: MagicMock
    ) -> None:
        """volume != 1.0 must append -filter:a to ffmpeg options."""
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
        )

        captured_options = {}

        def capture_init(
            self: Any,
            url: str,
            *,
            executable: str,
            before_options: str,
            options: str,
            codec: Optional[str] = None,
            bitrate: Optional[int] = None,
        ) -> None:
            noop_ffmpeg_init(self)
            captured_options["options"] = options

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(qobj, channel, volume=0.5)

        assert "volume=0.5" in captured_options["options"]

    async def test_yt_stream_seeks_on_both_sides_when_ts_is_set(
        self, mock_ctx: MagicMock
    ) -> None:
        """Two-pass seek: `-ss N` before -i for the range request, `-ss 0` after it to
        drop the pre-roll the input seek lands in. Input-side alone measured 5-10s
        early (webm cluster granularity) — which position_secs would then overstate
        on every surface. The volume filter must NOT follow the seek to the input
        side: ffmpeg silently ignores -filter:a placed ahead of the input."""
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=90,
        )

        captured_options = {}

        def capture_init(
            self: Any,
            url: str,
            *,
            executable: str,
            before_options: str,
            options: str,
            codec: Optional[str] = None,
            bitrate: Optional[int] = None,
        ) -> None:
            noop_ffmpeg_init(self)
            captured_options["options"] = options
            captured_options["before_options"] = before_options

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(qobj, channel, volume=0.5)

        assert "-ss 90" in captured_options["before_options"]
        assert "-ss 0" in captured_options["options"]
        assert "-ss 90" not in captured_options["options"]
        assert "volume=0.5" in captured_options["options"]
        assert "volume" not in captured_options["before_options"]

    async def test_a_zero_timestamp_is_not_a_seek(self, mock_ctx: MagicMock) -> None:
        """`?t=0` is a real input (sources.py int()s it), and "start at the start" is
        what no seek already does. Taking the seek path for it shipped a two-pass -ss
        that costs an Opus pre-skip packet for nothing, and made "no seek" and "seek
        to zero" two different code paths."""
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=0,
        )
        captured: dict[str, str] = {}

        def capture_init(
            self: Any,
            url: str,
            *,
            before_options: str,
            options: str,
            **kwargs: Any,
        ) -> None:
            noop_ffmpeg_init(self)
            captured["before_options"] = before_options
            captured["options"] = options

        with (
            patch("src.youtube._ytdlp_extract", return_value=_fake_ytdl_data()),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(qobj, AsyncMock(spec=discord.TextChannel))

        assert "-ss" not in captured["before_options"]
        assert "-ss" not in captured["options"]

    async def test_yt_stream_carries_ts_as_start_offset(
        self, mock_ctx: MagicMock
    ) -> None:
        """QueueObject.ts must survive onto the YTDL object — loop() backdates
        play_start_epoch by it so crash recovery resumes at the true position."""
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=90,
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            result = await YTDL.yt_stream(qobj, channel)

        assert result.start_offset == 90

    async def test_yt_stream_start_offset_zero_without_ts(
        self, mock_ctx: MagicMock
    ) -> None:
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            result = await YTDL.yt_stream(qobj, channel)

        assert result.start_offset == 0

    async def test_yt_stream_carries_the_enqueue_stamps(
        self, mock_ctx: MagicMock
    ) -> None:
        """The only hop from QueueObject into the object the loop plays, and so
        the only route by which queued_at/queue_position reach
        HistoryEntry.from_song, the outbox and play_history. Zeroing it left the
        whole suite green while the feature recorded 0/0 for every play."""
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            queued_at=1752529000.5,
            queue_position=4,
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            result = await YTDL.yt_stream(qobj, channel)

        assert result.queued_at == 1752529000.5
        assert result.queue_position == 4


class TestStreamUrlTtl:
    def test_caps_ttl_regardless_of_expire(self) -> None:
        """A URL claiming hours of life is still only cached for the cap: YouTube
        revokes long before `expire`, so trusting it replays a revoked URL for
        hours and the song fails every time."""
        future = int(time.time()) + 7200  # 2h from now
        url = f"https://r2.googlevideo.com/stream?expire={future}&other=x"
        assert _stream_url_ttl(url) == 1800

    def test_expire_shortens_ttl_below_the_cap(self) -> None:
        """Near the end of a URL's life `expire` binds instead of the cap."""
        future = int(time.time()) + 2400  # 40m from now
        url = f"https://r2.googlevideo.com/stream?expire={future}&other=x"
        ttl = _stream_url_ttl(url)
        assert ttl is not None
        assert 2400 - 1800 - 5 <= ttl <= 2400 - 1800 + 5

    def test_reads_expire_from_hls_manifest_path_segment(self) -> None:
        """HLS manifest URLs — the muxed formats the degraded fallback rung
        serves — carry expire as a path segment, not a query param. Missing it
        would leave the entire fallback rung uncached: a full re-extract on
        every play of every degraded song."""
        future = int(time.time()) + 7200
        url = (
            "https://manifest.googlevideo.com/api/manifest/hls_playlist"
            f"/expire/{future}/ei/abcdefgh/id/xyz/playlist/index.m3u8"
        )
        assert _stream_url_ttl(url) == 1800

    def test_returns_none_when_no_expire_param(self) -> None:
        ttl = _stream_url_ttl("https://r2.googlevideo.com/stream?other=x")
        assert ttl is None

    def test_returns_none_when_already_expired(self) -> None:
        past = int(time.time()) - 100
        url = f"https://r2.googlevideo.com/stream?expire={past}"
        assert _stream_url_ttl(url) is None

    def test_returns_none_when_ttl_too_short(self) -> None:
        soon = int(time.time()) + 30  # 30s — below 60s threshold
        url = f"https://r2.googlevideo.com/stream?expire={soon}"
        assert _stream_url_ttl(url) is None

    def test_returns_none_on_non_numeric_expire(self) -> None:
        ttl = _stream_url_ttl("https://r2.googlevideo.com/stream?expire=notanumber")
        assert ttl is None


class TestRevokedStreamUrl:
    """The regression this guards: YouTube revoked a cached stream URL, the bot replayed
    it on every -play of that song, and each attempt died silently in ffmpeg."""

    async def _cache(
        self, fake_redis: aioredis.Redis, webpage_url: str, title: str = "Revoked Song"
    ) -> None:
        await fake_redis.set(
            f"ytdl:stream:{webpage_url}",
            wire.dumps(_fake_ytdl_data(webpage_url=webpage_url, title=title)),
            ex=1800,
        )

    async def test_revoked_cached_url_is_dropped_and_re_extracted(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        webpage_url = "https://yt.com/v=revoked"
        await self._cache(fake_redis, webpage_url)
        # The cached URL is dead; the freshly extracted replacement plays.
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]
        fresh = _fake_ytdl_data(webpage_url=webpage_url, title="Fresh Song")
        qobj = QueueObject(
            webpage_url=webpage_url, title="Revoked Song", requester=mock_ctx.author
        )
        channel = AsyncMock(spec=discord.TextChannel)

        with (
            patch("src.youtube._ytdlp_extract", return_value=fresh) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        mock_extract.assert_called_once()
        assert song.title == "Fresh Song"
        # Re-cached with the URL that actually played, not the revoked one.
        raw = await fake_redis.get(f"ytdl:stream:{webpage_url}")
        assert raw is not None
        cached = json.loads(raw)
        assert cached["url"] == fresh["url"]

    async def test_unconfirmed_cached_url_is_dropped_and_re_extracted(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The live incident, end to end: a cached URL whose host accepts nothing makes
        the probe hit its own deadline. Leaving the entry is what made ONE song
        unplayable for its whole TTL, since every replay re-read it and never reached
        the DEAD-only re-extract. Re-extracting escapes onto a different CDN edge."""
        webpage_url = "https://yt.com/v=blackholed"
        await self._cache(fake_redis, webpage_url)
        # Probe blocked on the cached URL; the replacement's edge answers.
        playable_urls.side_effect = [StreamProbe.UNCONFIRMED, StreamProbe.PLAYABLE]
        fresh = _fake_ytdl_data(webpage_url=webpage_url, title="Fresh Edge")
        qobj = QueueObject(
            webpage_url=webpage_url, title="Stuck Song", requester=mock_ctx.author
        )
        channel = AsyncMock(spec=discord.TextChannel)

        with (
            patch("src.youtube._ytdlp_extract", return_value=fresh) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        mock_extract.assert_called_once()
        assert song.title == "Fresh Edge"
        raw = await fake_redis.get(f"ytdl:stream:{webpage_url}")
        assert raw is not None
        assert json.loads(raw)["url"] == fresh["url"]

    async def test_unconfirmed_fresh_url_still_plays_but_is_not_cached(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A probe that never completed says nothing about the URL, so the song still
        plays — re-extracting would only mint another URL nobody can probe. It caches,
        but only briefly: refusing outright stops the cache repopulating for as long as
        probes keep failing, which multiplies extraction load against YouTube."""
        webpage_url = "https://yt.com/v=unprobeable"
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        qobj = QueueObject(
            webpage_url=webpage_url, title="Unprobeable Song", requester=mock_ctx.author
        )
        channel = AsyncMock(spec=discord.TextChannel)

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url, title="Plays"),
            ) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        assert song.title == "Plays"
        # Exactly one extraction: an unconfirmed FRESH URL has nowhere better to go.
        mock_extract.assert_called_once()
        # Cached, but capped well under the 30-minute ceiling a confirmed URL earns.
        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is not None
        ttl = await fake_redis.ttl(f"ytdl:stream:{webpage_url}")
        assert 0 < ttl <= _UNCONFIRMED_STREAM_TTL

    async def test_raises_when_youtube_refuses_even_a_fresh_url(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Both attempts refused — surface it so the player reports a failed song
        instead of handing ffmpeg a URL that will 403 into silence."""
        webpage_url = "https://yt.com/v=always_dead"
        await self._cache(fake_redis, webpage_url)
        playable_urls.return_value = StreamProbe.DEAD
        qobj = QueueObject(
            webpage_url=webpage_url, title="Dead Song", requester=mock_ctx.author
        )
        channel = AsyncMock(spec=discord.TextChannel)

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
            pytest.raises(RuntimeError, match="refused the audio stream"),
        ):
            await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is None

    async def test_unplayable_fresh_url_is_never_cached(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """prefetch_stream must not cache a URL that is already dead."""
        webpage_url = "https://yt.com/v=prefetch_dead"
        qobj = QueueObject(
            webpage_url=webpage_url, title="Prefetch Song", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._probe_stream_url",
                AsyncMock(return_value=StreamProbe.DEAD),
            ),
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
        ):
            await YTDL.prefetch_stream(qobj, redis=fake_redis)

        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is None

    async def test_unconfirmed_fresh_url_is_cached_only_briefly(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The prefetch/yt_source half of the same rule. An unconfirmed URL was only
        un-refused, never proven, so it gets minutes rather than the full ceiling —
        long enough to keep the cache working through a blip, short enough that a wrong
        entry cannot hold a song down."""
        webpage_url = "https://yt.com/v=prefetch_unconfirmed"
        qobj = QueueObject(
            webpage_url=webpage_url, title="Prefetch Song", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._probe_stream_url",
                AsyncMock(return_value=StreamProbe.UNCONFIRMED),
            ),
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
        ):
            await YTDL.prefetch_stream(qobj, redis=fake_redis)

        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is not None
        ttl = await fake_redis.ttl(f"ytdl:stream:{webpage_url}")
        assert 0 < ttl <= _UNCONFIRMED_STREAM_TTL

    async def test_dropped_cache_entry_stays_gone_when_the_replacement_is_uncacheable(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Pins the cache_del itself. Every other unconfirmed-cached test lets the
        replacement URL be written, which overwrites the key and hides whether the drop
        happened at all. Here the fresh URL carries no expiry, so _cache_stream declines
        the write and only an actual delete can leave the key absent."""
        webpage_url = "https://yt.com/v=drop_pinned"
        await self._cache(fake_redis, webpage_url)
        playable_urls.side_effect = [StreamProbe.UNCONFIRMED, StreamProbe.PLAYABLE]
        # No `expire` -> _stream_url_ttl returns None -> nothing is cached for it.
        fresh = _fake_ytdl_data(webpage_url=webpage_url, url="https://cdn/no-expiry")
        qobj = QueueObject(
            webpage_url=webpage_url, title="Drop", requester=mock_ctx.author
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fresh),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is None

    async def test_unconfirmed_cached_url_does_not_spend_the_reextract_budget(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A probe that never completed is not evidence, so dropping the entry it
        describes must be free. Charged against the budget, the resolve would leave the
        loop having never asked yt-dlp anything."""
        webpage_url = "https://yt.com/v=budget"
        await self._cache(fake_redis, webpage_url)
        playable_urls.side_effect = [
            StreamProbe.UNCONFIRMED,  # cached entry: free drop
            StreamProbe.PLAYABLE,  # the one real extraction still gets its chance
        ]
        qobj = QueueObject(
            webpage_url=webpage_url, title="Budget", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url, title="Fresh"),
            ) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.title == "Fresh"
        assert mock_extract.call_count == 1  # the drop cost nothing

    async def test_gives_up_once_the_extraction_budget_is_spent(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The budget is extractions, not loop turns, and one dead FRESH url is the
        ceiling: a re-mint returns the same edge and format, so whatever refused that
        url is not something an identical call can vary."""
        webpage_url = "https://yt.com/v=budget_exhausted"
        await self._cache(fake_redis, webpage_url)
        playable_urls.side_effect = [
            StreamProbe.UNCONFIRMED,  # cached entry: free drop, no budget spent
            StreamProbe.DEAD,  # the one real extraction
            StreamProbe.DEAD,  # unused at budget 1; keeps a raised budget failing on
            # the call-count assertion rather than on an exhausted mock
        ]
        qobj = QueueObject(
            webpage_url=webpage_url, title="Exhausted", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
            pytest.raises(RuntimeError, match="refused the audio stream"),
        ):
            await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert mock_extract.call_count == 1

    async def test_the_extraction_budget_is_a_dial_not_a_hardcoded_two(
        self,
        mock_ctx: MagicMock,
        fake_redis: aioredis.Redis,
        playable_urls: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The loop reads _MAX_STREAM_EXTRACTIONS rather than counting turns, so raising
        it restores multi-extraction recovery with no other edit. Pinned because the
        shipped value is 1, which leaves the "budget remains" branch unreachable — and
        an unreachable branch rots silently, so the one change that would revive it has
        to be covered."""
        monkeypatch.setattr("src.youtube._MAX_STREAM_EXTRACTIONS", 2)
        webpage_url = "https://yt.com/v=dial"
        playable_urls.side_effect = [
            StreamProbe.DEAD,  # first real extraction
            StreamProbe.PLAYABLE,  # the raised budget buys a second, and it wins
        ]
        qobj = QueueObject(
            webpage_url=webpage_url, title="Dial", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url, title="Second"),
            ) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.title == "Second"
        assert mock_extract.call_count == 2

    async def test_unhealthy_probe_path_serves_the_cached_url_untouched(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Once enough probes in a row fail to complete, the probe — not the URL — is
        what is broken. Dropping every entry then converts a local fault into a global
        one: nothing repopulates the cache and every song re-extracts."""
        webpage_url = "https://yt.com/v=streak"
        await self._cache(fake_redis, webpage_url, title="Cached Original")
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        for _ in range(_UNCONFIRMED_STREAK_LIMIT):
            await _probe_stream_url("https://anything")
        assert probe_path_looks_broken()

        qobj = QueueObject(
            webpage_url=webpage_url, title="Streak", requester=mock_ctx.author
        )
        with (
            patch("src.youtube._ytdlp_extract") as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.title == "Cached Original"
        mock_extract.assert_not_called()
        assert await fake_redis.get(f"ytdl:stream:{webpage_url}") is not None

    async def test_a_completed_probe_clears_the_unhealthy_streak(self) -> None:
        """One probe that reaches the host proves the path works; the streak must not
        latch, or a single bad minute would disable probing until restart."""
        with patch("src.youtube._probe_stream_url", new=_probe_stream_url):
            for _ in range(_UNCONFIRMED_STREAK_LIMIT):
                await _probe_stream_url("")  # empty URL -> DEAD, a completed verdict
        assert not probe_path_looks_broken()

    async def test_prefetch_never_re_extracts_an_unconfirmed_cached_url(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """_cancel_prefetch() awaits this task and an executor job cannot be
        interrupted, so a re-extraction here would put an uninterruptible wait in front
        of every -clear/-shuffle/-remove. The play-time resolve decides instead."""
        webpage_url = "https://yt.com/v=prefetch_noreextract"
        await self._cache(fake_redis, webpage_url, title="Cached Original")
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        qobj = QueueObject(
            webpage_url=webpage_url, title="Prefetch", requester=mock_ctx.author
        )

        with (
            patch("src.youtube._ytdlp_extract") as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(
                qobj,
                AsyncMock(spec=discord.TextChannel),
                redis=fake_redis,
                allow_reextract=False,
            )

        assert song.title == "Cached Original"
        mock_extract.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (200, StreamProbe.PLAYABLE),
            (206, StreamProbe.PLAYABLE),
            # 400 exactly: the boundary. Without it `< 400` can drift to `<= 400`
            # and nothing notices, because every other refusal is 403/404.
            (400, StreamProbe.DEAD),
            (403, StreamProbe.DEAD),
            (404, StreamProbe.DEAD),
            (429, StreamProbe.UNCONFIRMED),
            (503, StreamProbe.UNCONFIRMED),
        ],
    )
    async def test_probe_maps_status_to_verdict(
        self, status: int, expected: StreamProbe
    ) -> None:
        """Pins the whole mapping, not just the refusal. Nothing else in the suite
        drives a 2xx through the real probe — every other caller patches it out — so a
        success that stopped mapping to PLAYABLE would only surface as songs silently
        never being cached. 429 and 5xx say "not right now" exactly as a timeout does,
        so they must not delete a cache entry."""
        response = MagicMock()
        response.status = status
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch("src.youtube._get_probe_session", return_value=session):
            assert await _probe_stream_url("https://cdn/x") is expected

    async def test_a_signed_hls_path_is_probed_without_being_requoted(self) -> None:
        """yarl requotes a plain URL string, decoding the %3D/%3B that an HLS
        manifest carries INSIDE its signed path (`sgoap/gir%3Dyes%3Bitag%3D140`).
        Google signs the encoded form, so the requoted URL 403s and the probe called
        every live stream and every HLS rung of the format ladder DEAD — while ffmpeg
        played the same URL. Verified live: requoted 403, encoded 200."""
        url = (
            "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/"
            "sgoap/gir%3Dyes%3Bitag%3D140/xpc/EgVo2aDSNQ%3D%3D/index.m3u8"
        )
        response = MagicMock()
        response.status = 200
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch("src.youtube._get_probe_session", return_value=session):
            assert await _probe_stream_url(url) is StreamProbe.PLAYABLE

        (sent,) = session.get.call_args.args
        # A plain str is what aiohttp requotes: it builds URL(str) itself, and only a
        # URL handed in already-encoded survives that step intact.
        assert isinstance(sent, URL)
        assert str(sent) == url
        assert str(URL(str(sent))) != url, (
            "yarl no longer requotes this shape — the fix may be obsolete, but do not "
            "delete it without re-measuring against a live manifest URL"
        )

    async def test_a_probe_bug_is_logged_at_error_not_swallowed_as_a_verdict(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A defect in this function is not evidence about the URL. It still answers
        UNCONFIRMED — no probe bug may cost a song — but at ERROR, or a session left
        dead reads as a flaky CDN for the life of the process. A real TypeError was
        swallowed as UNCONFIRMED once; only the log level tells them apart."""
        session = MagicMock()
        session.get.side_effect = TypeError("unexpected keyword")
        with patch("src.youtube._get_probe_session", return_value=session):
            with caplog.at_level(logging.ERROR):
                assert await _probe_stream_url("https://cdn/x") is (
                    StreamProbe.UNCONFIRMED
                )
        assert any(
            r.levelno == logging.ERROR and "failed unexpectedly" in r.getMessage()
            for r in caplog.records
        )

    async def test_a_network_failure_stays_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The ordinary case must not be promoted alongside it — a blocked probe is
        routine and would drown the signal the ERROR arm exists to carry."""
        session = MagicMock()
        session.get.side_effect = aiohttp.ClientConnectionError("refused")
        with patch("src.youtube._get_probe_session", return_value=session):
            with caplog.at_level(logging.DEBUG):
                assert await _probe_stream_url("https://cdn/x") is (
                    StreamProbe.UNCONFIRMED
                )
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_resolve_records_the_probe_verdict_on_the_span(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The verdict is the trace-side signal for the whole incident class, and it is
        what a Loki/Tempo query joins a user report to. Nothing else asserts it, so it
        can be dropped or misnamed with every behavioural test still green."""
        webpage_url = "https://yt.com/v=span_attr"
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        qobj = QueueObject(
            webpage_url=webpage_url, title="Span", requester=mock_ctx.author
        )
        attrs: dict[str, Any] = {}
        span = MagicMock()
        span.set_attribute = lambda k, v: attrs.__setitem__(k, v)
        # The patch is module-wide, so ytdlp_pool's context carrier sees this span too
        # and formats its ids. An invalid context makes it return {} instead.
        span.get_span_context.return_value.is_valid = False

        with (
            patch("src.youtube.trace.get_current_span", return_value=span),
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert attrs["ytdl.stream_probe"] == StreamProbe.UNCONFIRMED.value

    async def test_probe_and_cache_records_the_verdict_on_the_span(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The prefetch/yt_source half. Without it, "we silently stopped caching
        everything because probes are failing" is indistinguishable in a trace from
        "uncacheable, no usable expiry" and from a revoked URL."""
        webpage_url = "https://yt.com/v=span_prefetch"
        qobj = QueueObject(
            webpage_url=webpage_url, title="SpanPrefetch", requester=mock_ctx.author
        )
        attrs: dict[str, Any] = {}
        span = MagicMock()
        span.set_attribute = lambda k, v: attrs.__setitem__(k, v)
        # The patch is module-wide, so ytdlp_pool's context carrier sees this span too
        # and formats its ids. An invalid context makes it return {} instead.
        span.get_span_context.return_value.is_valid = False

        with (
            patch("src.youtube.trace.get_current_span", return_value=span),
            patch(
                "src.youtube._probe_stream_url",
                AsyncMock(return_value=StreamProbe.UNCONFIRMED),
            ),
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
        ):
            await YTDL.prefetch_stream(qobj, redis=fake_redis)

        assert attrs["ytdl.stream_probe"] == StreamProbe.UNCONFIRMED.value

    async def test_unconfirmed_fresh_url_still_records_its_serving_format(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """_record_serving_format is the once-per-format warning that a muxed/HLS
        fallback has taken over — the early-warning system for YouTube-side change.
        Dropping it on this path would silence it with no other symptom."""
        webpage_url = "https://yt.com/v=fmt_unconfirmed"
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        qobj = QueueObject(
            webpage_url=webpage_url, title="Fmt", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
            patch("src.youtube._record_serving_format") as mock_record,
        ):
            await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        mock_record.assert_called()

    async def test_unhandled_probe_verdict_raises_rather_than_being_treated_as_dead(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The DEAD arm is reached by elimination. A fourth StreamProbe member would
        silently inherit "YouTube revoked this URL" — deleting cache entries and
        mislabelling spans — so the arm asserts what it is rather than assuming."""
        webpage_url = "https://yt.com/v=bogus_verdict"
        # Verdict-shaped (it has .value, which the span attribute reads) but not a
        # member — exactly what adding a fourth StreamProbe would look like here.
        playable_urls.return_value = cast(
            StreamProbe, SimpleNamespace(value="not-a-verdict")
        )
        qobj = QueueObject(
            webpage_url=webpage_url, title="Bogus", requester=mock_ctx.author
        )

        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=_fake_ytdl_data(webpage_url=webpage_url),
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
            pytest.raises(AssertionError, match="unhandled stream probe verdict"),
        ):
            await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

    async def test_probe_opens_the_request_the_way_ffmpeg_does(self) -> None:
        """A revoked URL still answers 206 to a *ranged* GET while refusing
        the open-ended one ffmpeg actually sends. Probing with a Range header (or HEAD)
        reports a dead URL as healthy — which is the bug this whole path exists to catch.
        """
        response = MagicMock()
        response.status = 403
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=response)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with patch("aiohttp.ClientSession.get", return_value=ctx) as mock_get:
            probe = await _probe_stream_url("https://r2.googlevideo.com/s")
        assert probe is StreamProbe.DEAD

        assert "headers" not in mock_get.call_args.kwargs

    async def test_probe_failure_is_unconfirmed_not_dead(self) -> None:
        """A probe that cannot complete must never be the reason a song refuses to play.
        UNCONFIRMED keeps it playing; not being PLAYABLE keeps it out of the cache."""
        with patch(
            "aiohttp.ClientSession.get", side_effect=OSError("network unreachable")
        ):
            probe = await _probe_stream_url("https://r2.googlevideo.com/stream")

        assert probe is StreamProbe.UNCONFIRMED
        assert probe is not StreamProbe.DEAD

    async def test_probe_timeout_is_unconfirmed(self) -> None:
        """The shape the live incident took: the edge accepted nothing, so the probe hit
        its own deadline rather than getting a status back."""
        with patch("aiohttp.ClientSession.get", side_effect=asyncio.TimeoutError()):
            probe = await _probe_stream_url("https://r2.googlevideo.com/stream")

        assert probe is StreamProbe.UNCONFIRMED

    async def test_empty_url_is_dead(self) -> None:
        assert await _probe_stream_url("") is StreamProbe.DEAD


class TestPrefetchStreamConfirm:
    """`confirm=True`: the gate an interrupt runs while the live song still plays."""

    _URL = "https://www.youtube.com/watch?v=confirmmmmm"

    async def _cache(self, redis: aioredis.Redis, **fields: Any) -> None:
        data = _fake_ytdl_data(webpage_url=self._URL, **fields)
        await redis.set(f"ytdl:stream:{self._URL}", wire.dumps(data), ex=1800)

    def _item(self, mock_ctx: MagicMock) -> QueueObject:
        return QueueObject(webpage_url=self._URL, title="C", requester=mock_ctx.author)

    async def test_a_recent_verdict_is_handed_back_unprobed(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        await self._cache(fake_redis, probed_at=time.time())
        with (
            patch("src.youtube._probe_stream_url", new=AsyncMock()) as probe,
            patch("src.youtube._ytdlp_extract") as extract,
        ):
            warmed = await YTDL.prefetch_stream(
                self._item(mock_ctx), redis=fake_redis, confirm=True
            )
        assert warmed is not None
        probe.assert_not_awaited()
        extract.assert_not_called()

    async def test_a_stale_verdict_is_probed_and_restamped(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The play inside _PROBE_REUSE_SECS reuses this verdict instead of
        probing again after the stop."""
        await self._cache(fake_redis, probed_at=time.time() - 300)
        with (
            patch(
                "src.youtube._probe_stream_url",
                new=AsyncMock(return_value=StreamProbe.PLAYABLE),
            ) as probe,
            patch("src.youtube._ytdlp_extract") as extract,
        ):
            warmed = await YTDL.prefetch_stream(
                self._item(mock_ctx), redis=fake_redis, confirm=True
            )
        assert warmed is not None
        probe.assert_awaited_once()
        extract.assert_not_called()
        raw = await fake_redis.get(f"ytdl:stream:{self._URL}")
        assert raw is not None
        assert time.time() - json.loads(raw)["probed_at"] < 5

    async def test_without_confirm_a_stale_verdict_is_not_probed(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The fire-and-forget warm leaves the probe to the play."""
        await self._cache(fake_redis, probed_at=time.time() - 300)
        with patch("src.youtube._probe_stream_url", new=AsyncMock()) as probe:
            warmed = await YTDL.prefetch_stream(self._item(mock_ctx), redis=fake_redis)
        assert warmed is not None
        probe.assert_not_awaited()

    async def test_nothing_playable_answers_none(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """A revoked URL that cannot be replaced: the caller stops nothing."""
        await self._cache(fake_redis, probed_at=time.time() - 300)
        with (
            patch(
                "src.youtube._probe_stream_url",
                new=AsyncMock(return_value=StreamProbe.DEAD),
            ),
            patch("src.youtube._ytdlp_extract", return_value=None),
        ):
            warmed = await YTDL.prefetch_stream(
                self._item(mock_ctx), redis=fake_redis, confirm=True
            )
        assert warmed is None


class TestCandidateLadderWalk:
    """A revoked URL used to cost a 3-5s re-extraction that re-selected the same
    format — curing a stale URL but not a format YouTube stopped serving. The ladder
    walks sideways first: next format, ~100ms probe, same extraction."""

    def _laddered(self, webpage_url: str, *format_ids: str) -> YTDLVideoInfo:
        """Stream data whose ladder is the given formats, best first: the head is the
        selected format at the top level, and only the ALTERNATIVES are stored under
        audio_candidates — the shape _cache_stream persists."""
        ladder = [_fmt(fid, "opus", 129.0, 48000) for fid in format_ids]
        return _fake_ytdl_data(
            webpage_url=webpage_url,
            audio_candidates=ladder[1:],
            **{k: ladder[0][k] for k in _CANDIDATE_FIELDS},
        )

    async def _cache(self, fake_redis: aioredis.Redis, data: YTDLVideoInfo) -> None:
        await fake_redis.set(
            f"ytdl:stream:{data['webpage_url']}", wire.dumps(data), ex=1800
        )

    async def _play(
        self, fake_redis: aioredis.Redis, webpage_url: str, author: Any, **kwargs: Any
    ) -> YTDL:
        qobj = QueueObject(
            webpage_url=webpage_url, title="Laddered Song", requester=author
        )
        with patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init):
            return await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis, **kwargs
            )

    async def test_a_dead_head_falls_sideways_without_re_extracting(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The headline behavior: the second rung plays, and yt-dlp is never called."""
        url = "https://yt.com/v=sideways"
        await self._cache(fake_redis, self._laddered(url, "251", "140", "249"))
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        with patch("src.youtube._ytdlp_extract") as mock_extract:
            song = await self._play(fake_redis, url, mock_ctx.author)

        mock_extract.assert_not_called()
        assert song.data.get("format_id") == "140"
        assert song.url == song.data["url"]

    async def test_a_promotion_leaves_the_shared_extraction_result_alone(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """_extract_once hands every joiner of one extraction the same dict, and the
        stream warm reads it while this resolve walks. A promotion written onto it
        would have the warm cache one format's URL under another's shape."""
        url = "https://yt.com/v=shared"
        shared = self._laddered(url, "251", "140")
        before = copy.deepcopy(shared)
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        with patch("src.youtube._extract_once", new=AsyncMock(return_value=shared)):
            resolved = await YTDL._resolve_playable_stream(
                QueueObject(webpage_url=url, title="Shared", requester=mock_ctx.author),
                fake_redis,
            )

        assert resolved.get("format_id") == "140"
        assert shared == before

    async def test_a_deprioritized_promotion_still_rewrites_the_ladder(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The retry path's cache coherence, and it is the COMMON path rather than an
        edge case: _retry_failed_stream invalidates the entry first, so every retry
        resolves fresh, walks with the failed format deprioritized, and re-caches.

        The reorder means the winner can land at index 0 while still differing from
        the format the entry was built around — so a rewrite gated on a non-zero
        index would persist `format_id: 140` over a ladder still headed by 251, and
        the next play would probe the blacklisted rung first, discard what the retry
        learned, and warn about the wrong format until the TTL lapsed.
        """
        url = "https://yt.com/v=retryladder"
        playable_urls.side_effect = [
            StreamProbe.PLAYABLE
        ]  # 140, walked first, is healthy

        qobj = QueueObject(
            webpage_url=url,
            title="Laddered Song",
            requester=mock_ctx.author,
            failed_format_ids=frozenset({"251"}),
        )
        with (
            patch(
                "src.youtube._ytdlp_extract",
                return_value=self._laddered(url, "251", "140", "249"),
            ),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.data.get("format_id") == "140"
        raw = await fake_redis.get(f"ytdl:stream:{url}")
        assert raw is not None, "the promotion must have re-cached the entry"
        cached = json.loads(cast(bytes, raw))
        assert cached["format_id"] == "140"
        # Asserted through the reconstruction, which is the only thing a later play
        # walks: rung 0 must be the URL this probe validated. Storing the head
        # separately is what USED to let the two disagree.
        ladder = YTDL._candidate_ladder(cast(YTDLVideoInfo, cached))
        ids = [c.get("format_id") for c in ladder]
        assert ids[0] == "140"
        # 251 is not dropped — it is demoted, since the usual cause is a URL revoked
        # between probe and first read, which a fresh extraction cures.
        assert "251" in ids

    async def test_the_winner_is_promoted_wholesale(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Not just the URL: the whole format shape, so _record_serving_format and
        YTDL's abr/asr/acodec describe what is actually playing."""
        url = "https://yt.com/v=promote"
        data = self._laddered(url, "251", "140")
        cast(dict[str, Any], data)["audio_candidates"][0].update(
            acodec="mp4a.40.2", abr=130.0, asr=44100
        )
        await self._cache(fake_redis, data)
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        song = await self._play(fake_redis, url, mock_ctx.author)

        assert song.acodec == "mp4a.40.2"
        assert song.asr == 44100

    async def test_a_promotion_rewrites_the_cache_entry(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Without the rewrite, the next play re-probes the same dead URL every time
        until the TTL lapses — re-diagnosing a failure already known."""
        url = "https://yt.com/v=rewrite"
        await self._cache(fake_redis, self._laddered(url, "251", "140", "249"))
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        await self._play(fake_redis, url, mock_ctx.author)

        raw = await fake_redis.get(f"ytdl:stream:{url}")
        assert raw is not None
        cached = json.loads(raw)
        assert cached["format_id"] == "140"
        # The winner is the top-level format now, so what is STORED is what follows
        # it — and the rung that failed is DEMOTED rather than deleted: deleting it
        # left two promotions pinning a single worst rung for the rest of the TTL with
        # nothing to fall back to, and a rung can fail for reasons that pass (one CDN
        # host 503ing) and deserve a later retry.
        assert [c["format_id"] for c in cached["audio_candidates"]] == ["249", "251"]

    async def test_a_promotion_clears_the_dead_formats_metadata(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The promotion REPLACES the format shape rather than merging over it.
        _candidate_shape omits keys a format does not carry, so a merge left the dead
        format's abr/asr in place and the Now Playing footer advertised a bitrate the
        stream was not using."""
        url = "https://yt.com/v=stale"
        data = self._laddered(url, "251", "140")
        alternative = cast(dict[str, Any], data)["audio_candidates"][0]
        del alternative["abr"]
        del alternative["asr"]
        await self._cache(fake_redis, data)
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        song = await self._play(fake_redis, url, mock_ctx.author)

        assert song.data.get("format_id") == "140"
        assert song.abr is None
        assert song.asr is None

    async def test_a_promotion_does_not_extend_the_entrys_life(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A promotion re-caches URLs from an extraction that may be nearly 30 minutes
        old. _STREAM_URL_MAX_TTL is measured from now, so an unbounded rewrite would
        hand them another full window — and two promotions ~90 minutes from one
        extraction — widening exactly the "probe says 200, ffmpeg 403s" gap the probe
        exists to close."""
        url = "https://yt.com/v=ttlcap"
        key = f"ytdl:stream:{url}"
        await fake_redis.set(key, wire.dumps(self._laddered(url, "251", "140")), ex=100)
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        await self._play(fake_redis, url, mock_ctx.author)

        ttl = await fake_redis.ttl(key)
        assert 0 < ttl <= 100, f"the entry's life was extended to {ttl}s"

    async def test_a_healthy_head_rewrites_nothing(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The common path stays one probe and zero writes."""
        url = "https://yt.com/v=healthy"
        await self._cache(fake_redis, self._laddered(url, "251", "140"))
        playable_urls.return_value = StreamProbe.PLAYABLE

        with patch("src.youtube.cache_set") as mock_set:
            song = await self._play(fake_redis, url, mock_ctx.author)

        mock_set.assert_not_called()
        assert playable_urls.await_count == 1
        assert song.data.get("format_id") == "251"

    async def test_a_whole_dead_ladder_falls_back_to_re_extraction(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Sideways first, in place second: only when every rung is dead does the
        entry get dropped and re-extracted."""
        url = "https://yt.com/v=all_dead"
        await self._cache(fake_redis, self._laddered(url, "251", "140"))
        fresh = self._laddered(url, "251")
        cast(dict[str, Any], fresh)["title"] = "Fresh Song"
        playable_urls.side_effect = [
            StreamProbe.DEAD,
            StreamProbe.DEAD,
            StreamProbe.PLAYABLE,
        ]

        with patch("src.youtube._ytdlp_extract", return_value=fresh) as mock_extract:
            song = await self._play(fake_redis, url, mock_ctx.author)

        mock_extract.assert_called_once()
        assert song.title == "Fresh Song"

    async def test_a_fresh_extraction_walks_its_own_ladder(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A cache miss gets the same treatment, and caches the rung that survived."""
        url = "https://yt.com/v=fresh_ladder"
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.PLAYABLE]

        with patch(
            "src.youtube._ytdlp_extract", return_value=self._laddered(url, "251", "140")
        ):
            song = await self._play(fake_redis, url, mock_ctx.author)

        assert song.data.get("format_id") == "140"
        raw = await fake_redis.get(f"ytdl:stream:{url}")
        assert raw is not None
        assert json.loads(raw)["format_id"] == "140"

    async def test_a_failed_format_is_tried_last_not_skipped(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A format that just 403'd mid-play is suspect, so the retry walks the
        others first — but it is deprioritized, never removed: a single-format
        video would otherwise have nothing left to try."""
        url = "https://yt.com/v=retry"
        await self._cache(fake_redis, self._laddered(url, "251", "140"))
        playable_urls.return_value = StreamProbe.PLAYABLE

        qobj = QueueObject(
            webpage_url=url,
            title="Retrying Song",
            requester=mock_ctx.author,
            failed_format_ids=frozenset({"251"}),
        )
        with patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.data.get("format_id") == "140"

    async def test_the_only_format_is_still_tried_after_it_failed(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Filtering instead of reordering would make the retry a guaranteed
        failure here — and "revoked between the probe and ffmpeg's first read", the
        common case, is cured by a fresh URL for the same format."""
        url = "https://yt.com/v=single"
        await self._cache(fake_redis, self._laddered(url, "251"))
        playable_urls.return_value = StreamProbe.PLAYABLE

        qobj = QueueObject(
            webpage_url=url,
            title="Single Format",
            requester=mock_ctx.author,
            failed_format_ids=frozenset({"251"}),
        )
        with patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init):
            song = await YTDL.yt_stream(
                qobj, AsyncMock(spec=discord.TextChannel), redis=fake_redis
            )

        assert song.data.get("format_id") == "251"

    async def test_entries_cached_before_the_ladder_existed_still_play(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Wire-compat: a pre-upgrade entry carries one URL and no candidates, which
        must read as a one-rung ladder rather than an empty one."""
        url = "https://yt.com/v=legacy"
        legacy = _fake_ytdl_data(webpage_url=url, title="Legacy Song")
        await self._cache(fake_redis, legacy)
        playable_urls.return_value = StreamProbe.PLAYABLE

        song = await self._play(fake_redis, url, mock_ctx.author)

        assert song.title == "Legacy Song"
        assert song.url == legacy["url"]

    async def test_an_unconfirmed_rung_ends_the_walk(
        self, playable_urls: AsyncMock
    ) -> None:
        """The ladder and the tri-state probe meet here. Every rung shares one host and
        one `expire`, so a probe that could not complete for the head will not complete
        for the rest: walking on would spend STREAM_PROBE_TIMEOUT per rung to learn
        nothing, then report a song dead that ffmpeg was never asked to play."""
        data = self._laddered("https://yt.com/v=blocked", "251", "140", "249")
        playable_urls.return_value = StreamProbe.UNCONFIRMED

        verdict, index = await YTDL._probe_candidate_ladder(data)

        assert verdict is StreamProbe.UNCONFIRMED
        assert index == 0
        assert playable_urls.await_count == 1

    async def test_an_unconfirmed_walk_does_not_serve_a_rung_proven_dead(
        self, playable_urls: AsyncMock
    ) -> None:
        """Stopping is not the same as standing still: the rungs already refused stay
        refused, so the walk promotes the rung it stopped ON. Returning the head
        instead would hand the caller a URL this very walk watched YouTube revoke."""
        data = self._laddered("https://yt.com/v=mixed", "251", "140", "249")
        playable_urls.side_effect = [StreamProbe.DEAD, StreamProbe.UNCONFIRMED]

        verdict, index = await YTDL._probe_candidate_ladder(data)

        assert verdict is StreamProbe.UNCONFIRMED
        assert index == 1
        assert data.get("format_id") == "140"


class TestStreamCache:
    async def test_cache_hit_skips_executor(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """Second yt_stream call with same URL should use Redis cache."""
        future = int(time.time()) + 7200
        cached_data = _fake_ytdl_data(
            url=f"https://r2.googlevideo.com/stream?expire={future}",
            webpage_url="https://yt.com/v=cache_hit",
            title="Cached Song",
        )
        await fake_redis.set(
            "ytdl:stream:https://yt.com/v=cache_hit",
            wire.dumps(cached_data),
            ex=3600,
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=cache_hit",
            title="Cached Song",
            requester=mock_ctx.author,
        )
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()

        with (
            patch("src.youtube._ytdlp_extract") as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            await YTDL.yt_stream(qobj, channel, redis=fake_redis)
        mock_extract.assert_not_called()

    async def test_cache_miss_calls_executor_and_populates_cache(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """On cache miss, executor is called and result is written to Redis."""
        fake_data = _fake_ytdl_data(
            webpage_url="https://yt.com/v=cache_miss",
            title="Miss Song",
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=cache_miss",
            title="Miss Song",
            requester=mock_ctx.author,
        )
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        mock_extract.assert_called_once()
        cached = await fake_redis.get("ytdl:stream:https://yt.com/v=cache_miss")
        assert cached is not None

    async def test_cache_graceful_on_redis_error(self, mock_ctx: MagicMock) -> None:
        """Redis failure during cache check must not crash yt_stream; executor is called."""
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=err")
        bad_redis = AsyncMock()
        bad_redis.get = AsyncMock(side_effect=ConnectionError("Redis down"))
        qobj = QueueObject(
            webpage_url="https://yt.com/v=err",
            title="Error Song",
            requester=mock_ctx.author,
        )
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            await YTDL.yt_stream(qobj, channel, redis=bad_redis)

        mock_extract.assert_called_once()


class TestRecordServingFormat:
    """_record_serving_format is the fallback-ladder telemetry: an audio-only serve is
    business as usual; a muxed A/V serve means the primary path is degraded — either
    the audio-only primary fell back to muxed-only or the fallback is serving."""

    @pytest.fixture(autouse=True)
    def _reset_warned_formats(self) -> Iterator[None]:
        _DEGRADED_FORMAT_WARNED.clear()
        yield
        _DEGRADED_FORMAT_WARNED.clear()

    def test_audio_only_format_never_warns(self) -> None:
        with patch("src.youtube.log") as mock_log:
            _record_serving_format(
                {"format_id": "251", "protocol": "https", "vcodec": "none"}
            )
        mock_log.warning.assert_not_called()

    def test_muxed_format_warns_once_per_format(self) -> None:
        """A real primary-client outage affects every song — one warning per format, not
        one per song."""
        muxed: YTDLVideoMetadata = {
            "format_id": "18",
            "protocol": "https",
            "vcodec": "avc1.42001E",
        }
        with patch("src.youtube.log") as mock_log:
            _record_serving_format(muxed)
            _record_serving_format(muxed)
        assert mock_log.warning.call_count == 1
        assert "format_id=18" in mock_log.warning.call_args.args[0]

    def test_distinct_muxed_formats_each_warn(self) -> None:
        with patch("src.youtube.log") as mock_log:
            _record_serving_format(
                {"format_id": "18", "protocol": "https", "vcodec": "avc1.42001E"}
            )
            _record_serving_format(
                {"format_id": "96", "protocol": "m3u8_native", "vcodec": "avc1.640028"}
            )
        assert mock_log.warning.call_count == 2

    def test_missing_vcodec_is_treated_as_healthy(self) -> None:
        """Cache entries written before vcodec was persisted must never warn —
        the song they describe may be perfectly healthy."""
        with patch("src.youtube.log") as mock_log:
            _record_serving_format({"format_id": "251", "protocol": "https"})
        mock_log.warning.assert_not_called()

    def test_format_shape_survives_the_cache_strip(self) -> None:
        """The shape fields must be in _STREAM_CACHE_FIELDS, or cache-hit plays would
        lose attribution and the degraded-primary signal would only fire on misses."""
        assert {"format_id", "protocol", "vcodec"} <= _STREAM_CACHE_FIELDS


class TestStreamExtractionSingleflight:
    """prefetch_stream and the playback loop's resolve build the same request for the
    same song. Today the unified play-path extraction pre-warms the stream cache so
    they rarely both run; a flat-resolved song has no such warm, and then the enqueue
    prefetch and the loop race on one video."""

    async def test_prefetch_and_loop_resolve_share_one_extraction(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        gate = asyncio.Event()
        calls = 0

        async def _slow(_request: Any) -> Any:
            nonlocal calls
            calls += 1
            await gate.wait()
            return _fake_ytdl_data(webpage_url="https://yt.com/v=race")

        qobj = QueueObject(
            webpage_url="https://yt.com/v=race",
            title="Raced Song",
            requester=mock_ctx.author,
        )
        with patch("src.youtube._run_extract", new=_slow):
            tasks = [
                asyncio.create_task(YTDL.prefetch_stream(qobj, redis=fake_redis)),
                asyncio.create_task(YTDL._resolve_playable_stream(qobj, fake_redis)),
            ]
            # Both must clear their cache read (several fakeredis awaits) and reach
            # the extraction before the gate opens, or the second one is a cache hit
            # and the test passes for the wrong reason.
            await asyncio.sleep(0.05)
            assert calls == 1
            gate.set()
            await asyncio.gather(*tasks)

        assert calls == 1

    async def test_a_second_song_is_still_its_own_extraction(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The key is per song: single-flighting collapses duplicates of one video,
        never two different ones."""
        gate = asyncio.Event()
        calls = 0

        async def _slow(request: Any) -> Any:
            nonlocal calls
            calls += 1
            await gate.wait()
            return _fake_ytdl_data(webpage_url=request.url)

        with patch("src.youtube._run_extract", new=_slow):
            tasks = [
                asyncio.create_task(
                    YTDL.prefetch_stream(
                        QueueObject(
                            webpage_url=f"https://yt.com/v=s{i}",
                            title="Song",
                            requester=mock_ctx.author,
                        ),
                        redis=fake_redis,
                    )
                )
                for i in range(2)
            ]
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.gather(*tasks)

        assert calls == 2


class TestPrefetchStream:
    """Its answer is a gate, not a hint: None means an extraction was tried and
    produced nothing, and _interject_flow stops what is already playing, so a
    head it could not extract must not get that far. Anything unprovable answers
    with the item — the bot plays without Redis."""

    async def test_a_failed_extraction_reports_not_warmed(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        from src.youtube import ExtractionError

        qobj = QueueObject(
            webpage_url="https://yt.com/v=pfg1", title="Boom", requester=mock_ctx.author
        )
        with patch("src.youtube._ytdlp_extract", side_effect=ExtractionError("nope")):
            assert await YTDL.prefetch_stream(qobj, redis=fake_redis) is None

    async def test_an_empty_extraction_reports_not_warmed(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pfg2",
            title="Nothing",
            requester=mock_ctx.author,
        )
        with patch("src.youtube._ytdlp_extract", return_value=None):
            assert await YTDL.prefetch_stream(qobj, redis=fake_redis) is None

    async def test_a_warmed_song_reports_warmed(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pfg3", title="Fine", requester=mock_ctx.author
        )
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=pfg3", title="Fine")
        with patch("src.youtube._ytdlp_extract", return_value=data):
            assert await YTDL.prefetch_stream(qobj, redis=fake_redis) is not None

    async def test_no_redis_reports_warmed(self, mock_ctx: MagicMock) -> None:
        """Nothing to warm and nothing provable — not a "not playable" answer."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pfg4",
            title="No Redis",
            requester=mock_ctx.author,
        )
        assert await YTDL.prefetch_stream(qobj, redis=None) is qobj

    async def test_an_already_cached_song_reports_warmed(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pfg5",
            title="Cached",
            requester=mock_ctx.author,
        )
        await fake_redis.set(
            "ytdl:stream:https://yt.com/v=pfg5",
            wire.dumps(
                _fake_ytdl_data(webpage_url="https://yt.com/v=pfg5", title="Cached")
            ),
        )
        with patch("src.youtube._ytdlp_extract") as extract:
            assert await YTDL.prefetch_stream(qobj, redis=fake_redis) is not None
        extract.assert_not_called()

    async def test_populates_cache_on_miss(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """prefetch_stream calls yt-dlp and writes to Redis when key is absent."""
        fake_data = _fake_ytdl_data(
            webpage_url="https://yt.com/v=pf1", title="Prefetch Song"
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pf1",
            title="Prefetch Song",
            requester=mock_ctx.author,
        )

        with patch(
            "src.youtube._ytdlp_extract", return_value=fake_data
        ) as mock_extract:
            await YTDL.prefetch_stream(qobj, redis=fake_redis)

        mock_extract.assert_called_once()
        cached = await fake_redis.get("ytdl:stream:https://yt.com/v=pf1")
        assert cached is not None
        assert json.loads(cached)["title"] == "Prefetch Song"

    async def test_no_op_when_redis_none(self, mock_ctx: MagicMock) -> None:
        """prefetch_stream returns immediately when redis is None — no exception."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pf2",
            title="No Redis",
            requester=mock_ctx.author,
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            await YTDL.prefetch_stream(qobj, redis=None)
        mock_extract.assert_not_called()

    async def test_no_op_when_already_cached(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """prefetch_stream skips yt-dlp extraction when the key is already in Redis."""
        fake_data = _fake_ytdl_data(webpage_url="https://yt.com/v=pf3")
        await fake_redis.set(
            "ytdl:stream:https://yt.com/v=pf3",
            wire.dumps(fake_data),
            ex=3600,
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pf3",
            title="Already Cached",
            requester=mock_ctx.author,
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            await YTDL.prefetch_stream(qobj, redis=fake_redis)
        mock_extract.assert_not_called()

    async def test_swallows_extraction_errors(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """prefetch_stream does not propagate yt-dlp exceptions. The failure is an
        ExtractionError because that is what production raises — the worker flattens
        yt-dlp's own unpicklable errors — so a bare Exception here would assert a
        shape the code can no longer produce."""
        from src.youtube import ExtractionError

        qobj = QueueObject(
            webpage_url="https://yt.com/v=pf4",
            title="Error Song",
            requester=mock_ctx.author,
        )
        with patch(
            "src.youtube._ytdlp_extract",
            side_effect=ExtractionError(
                "ERROR: [youtube] pf4: Video unavailable",
                original_type="DownloadError",
                expected=True,
                video_id="pf4",
            ),
        ):
            await YTDL.prefetch_stream(qobj, redis=fake_redis)
        cached = await fake_redis.get("ytdl:stream:https://yt.com/v=pf4")
        assert cached is None

    async def test_skips_write_when_ttl_too_short(
        self, mock_ctx: MagicMock, fake_redis: Redis
    ) -> None:
        """prefetch_stream does not cache a URL that is already near expiry."""
        soon = int(time.time()) + 30  # 30s — below the 60s threshold
        fake_data = _fake_ytdl_data(
            url=f"https://r2.googlevideo.com/stream?expire={soon}",
            webpage_url="https://yt.com/v=pf5",
        )
        qobj = QueueObject(
            webpage_url="https://yt.com/v=pf5",
            title="Nearly Expired",
            requester=mock_ctx.author,
        )
        with patch("src.youtube._ytdlp_extract", return_value=fake_data):
            await YTDL.prefetch_stream(qobj, redis=fake_redis)
        cached = await fake_redis.get("ytdl:stream:https://yt.com/v=pf5")
        assert cached is None


async def _stream_args(
    *,
    volume: float = 1.0,
    loudness: LoudnessMode = LoudnessMode.OFF,
    stderr: bytes = b"",
    spawn: Optional[Callable[..., Awaitable[Any]]] = None,
    **served: Any,
) -> tuple[Optional[str], str]:
    """The codec AND the output options yt_stream hands FFmpegOpusAudio for one
    serve, with a loudness scan that prints `stderr` unless `spawn` answers.

    Both, together, because they encode one invariant across two code paths:
    ffmpeg REFUSES `-c:a copy` alongside any filtergraph. Capturing only the
    codec is what let a mutation that always appends the volume filter survive
    the whole suite.
    """
    captured: dict[str, Any] = {}

    def capture_init(
        self: Any,
        url: str,
        *,
        codec: Optional[str] = None,
        options: Optional[str] = None,
        bitrate: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        noop_ffmpeg_init(self)
        captured["codec"] = codec
        captured["options"] = options or ""

    _, default_spawn = TestMeasureLoudness._child(stderr=stderr)
    # A remuxable YouTube serve, spelled out: opus, stereo, and one of the itags
    # known to be 20ms-framed. Every clause of the gate is defeatable per test.
    data = _fake_ytdl_data(
        **{"acodec": "opus", "audio_channels": 2, "format_id": "251", **served}
    )
    with (
        patch("src.youtube._ytdlp_extract", return_value=data),
        patch("asyncio.create_subprocess_exec", new=spawn or default_spawn),
        patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
    ):
        await YTDL.yt_stream(
            QueueObject(
                webpage_url="https://yt.com/v=x", title="Song", requester=MagicMock()
            ),
            AsyncMock(spec=discord.TextChannel),
            volume=volume,
            loudness=loudness,
        )
    return captured["codec"], captured["options"]


class TestOpusPassthrough:
    """Discord speaks Opus and ~90% of what YouTube serves here already IS Opus, so
    the encoder was spending a full lossy generation to arrive at the same thing.
    `codec="copy"` remuxes instead. discord.py resolves `codec` to 'copy' only for
    ('opus', 'libopus', 'copy') and to 'libopus' for everything else, INCLUDING None
    — so the gate is a plain codec string, and None is today's behavior."""

    async def _codec(self, **data_overrides: Any) -> Optional[str]:
        """The codec yt_stream hands FFmpegOpusAudio for this serve."""
        codec, _ = await _stream_args(**data_overrides)
        return codec

    async def test_an_opus_serve_is_remuxed(self) -> None:
        assert await self._codec() == "copy"

    async def test_an_aac_serve_is_still_encoded(self) -> None:
        """The muxed fallback rungs (itag 18, HLS 91-96) carry AAC."""
        assert await self._codec(acodec="mp4a.40.2", format_id="18") is None

    async def test_a_volume_filter_forces_the_encoder(self) -> None:
        """A filter has to touch samples, so it cannot ride the copy path."""
        assert await self._codec(volume=0.5) is None

    async def test_any_filter_forces_the_encoder_not_just_volume(self) -> None:
        """The invariant is "a filtergraph exists", not "volume is non-unity".

        Volume is only today's filter source. This stands in a future one (the
        per-guild loudness setting is the next) by making _audio_filters emit a
        filter yt_stream knows nothing about: the copy path must still refuse, or
        ffmpeg exits 234 with zero bytes and the player reports a refused stream.
        """
        with patch("src.youtube._audio_filters", return_value=["dynaudnorm"]):
            codec, options = await _stream_args()
        assert codec is None
        assert "-filter:a dynaudnorm" in options

    async def test_filters_are_joined_into_one_chain(self) -> None:
        """One -filter:a, comma-separated — a second flag would silently replace
        the first rather than adding to it."""
        with patch("src.youtube._audio_filters", return_value=["volume=0.5", "anull"]):
            _, options = await _stream_args()
        assert options.count("-filter:a") == 1
        assert "-filter:a volume=0.5,anull" in options

    async def test_a_missing_codec_is_not_assumed_to_be_opus(self) -> None:
        """Pre-upgrade cache entries and extractors that report nothing must fall to
        the encoder, not be guessed into a remux that ffmpeg would then refuse."""
        assert await self._codec(acodec=None) is None

    async def test_a_surround_serve_is_never_remuxed(self) -> None:
        """`-c:a copy` copies OpusHead too, so a 5.1 stream reaches Discord as
        6-channel multistream and clients decode only the front pair — centre-channel
        vocals silently vanish. yt-dlp sorts `channels` ABOVE `acodec`, so bestaudio
        really does select itag 338 on videos that carry it; `-ac 2` used to downmix.
        """
        assert await self._codec(audio_channels=6, format_id="338") is None

    async def test_an_unknown_channel_count_is_not_assumed_to_be_stereo(self) -> None:
        """Not every extractor populates audio_channels, and the safe reading of
        absent is "re-encode" — the encoder path is correct for every input."""
        assert await self._codec(audio_channels=None) is None

    async def test_a_mono_serve_is_remuxed(self) -> None:
        """Mono stays mono rather than being upmixed by `-ac 2`, which is the honest
        rendering of the source and decodes correctly at the client."""
        assert await self._codec(audio_channels=1) == "copy"

    async def test_an_opus_format_outside_the_allowlist_is_encoded(self) -> None:
        """Packet duration is the reason. `read()` counts packets and every position
        surface is frames x 20ms, but Opus may legally be 60ms-framed — which plays
        at 3x speed and reads a third of its true position. yt-dlp reports no frame
        duration, so anything but YouTube's known-20ms itags takes the encoder.
        SoundCloud's http_opus is exactly this case.
        """
        assert await self._codec(format_id="http_opus_0_0") is None

    @pytest.mark.parametrize("format_id", ["251-23", "250-0", "249-7", "251-104"])
    async def test_one_track_of_a_multi_track_video_is_remuxed(
        self, format_id: str
    ) -> None:
        """A video with dubbed audio numbers its tracks, and the format id of the
        one served is the itag plus that number. The encode is the itag's own:
        measured 20 ms on every packet of 249-N, 250-N and 251-N across four videos.
        See docs/ARCHITECTURE.md#audio-pipeline."""
        assert await self._codec(format_id=format_id) == "copy"

    @pytest.mark.parametrize(
        "format_id",
        [
            # A different encode of the itag, whose framing nobody has measured.
            "251-drc",
            "251-drc-3",
            "251-3-drc",
            # Not an itag and a track number.
            "251-",
            "-251",
            "251-x",
            "251 ",
            "2510",
            "774-3",
            # Decimal digits str.isdigit() admits and no itag is.
            "251-\u0663",
            "\u0662\u0665\u0661",
        ],
    )
    async def test_any_other_suffix_is_encoded(self, format_id: str) -> None:
        assert await self._codec(format_id=format_id) is None

    async def test_the_volume_filter_and_the_copy_codec_are_mutually_exclusive(
        self,
    ) -> None:
        """The invariant, asserted directly rather than inferred from two separate
        tests: ffmpeg exits 234 with zero bytes on `-c:a copy` plus `-filter:a`, and
        the player would blame YouTube and burn the whole retry budget for it.
        """
        for volume in (1.0, 0.5, 2.0):
            codec, options = await _stream_args(volume=volume)
            assert codec != "copy" or "-filter:a" not in options, (
                f"volume={volume} produced codec={codec!r} options={options!r}"
            )


class TestYTStreamCarriedFields:
    """A playing song becomes a QueueObject again — a neutralized prefetch, an
    interjection's resume tail, a stream retry — so anything QueueObject carries and
    YTDL does not is silently dropped at that rebuild. `user_input` and `persisted`
    have each been lost this way before."""

    async def _stream(self, qobj: QueueObject) -> YTDL:
        with (
            patch("src.youtube._ytdlp_extract", return_value=_fake_ytdl_data()),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            return await YTDL.yt_stream(qobj, AsyncMock(spec=discord.TextChannel))

    async def test_user_input_survives(self, mock_ctx: MagicMock) -> None:
        """The only surviving record of the collection link -remove matches on: a
        search entry's ytsearch is a title this code generated."""
        song = await self._stream(
            QueueObject(
                webpage_url="https://www.youtube.com/watch?v=test",
                title="Test Song",
                requester=mock_ctx.author,
                user_input="https://open.spotify.com/album/abc",
            )
        )
        assert song.user_input == "https://open.spotify.com/album/abc"

    async def test_persisted_survives(self, mock_ctx: MagicMock) -> None:
        """A crash-recovered song was never RPUSHed to the Redis list. Rebuilt as
        persisted=True, its next dequeue LPOPs an entry that belongs to an unrelated
        still-queued song — deleting it, with no error."""
        song = await self._stream(
            QueueObject(
                webpage_url="https://www.youtube.com/watch?v=test",
                title="Test Song",
                requester=mock_ctx.author,
                persisted=False,
            )
        )
        assert song.persisted is False

    async def test_retry_state_survives(self, mock_ctx: MagicMock) -> None:
        """The loop reads both off the PLAYING song to decide whether to retry."""
        song = await self._stream(
            QueueObject(
                webpage_url="https://www.youtube.com/watch?v=test",
                title="Test Song",
                requester=mock_ctx.author,
                stream_attempts=2,
                failed_format_ids=frozenset({"251"}),
            )
        )
        assert song.stream_attempts == 2
        assert song.failed_format_ids == frozenset({"251"})


class TestYTStreamInterjectionFlags:
    async def test_flags_carried_onto_ytdl(self, mock_ctx: MagicMock) -> None:
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=90,
            is_resume=True,
            start_paused=True,
        )

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            result = await YTDL.yt_stream(qobj, channel)

        assert result.is_resume is True
        assert result.start_paused is True
        assert result.interjected is False

    @pytest.mark.parametrize("is_resume", [False, True])
    async def test_no_notice_is_sent_from_construction_but_the_seek_remains(
        self, mock_ctx: MagicMock, is_resume: bool
    ) -> None:
        """yt_stream sends no user notice any more — every one moved to the loop's
        start path (test_musicplayer.py::TestStartOffsetAnnounce). The -ss seek stays.

        `is_resume=False` is the case that changed: resume entries were already
        silent here, so covering only those would pass against the old code too."""
        fake_data = _fake_ytdl_data()
        channel = AsyncMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        qobj = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=test",
            title="Test Song",
            requester=mock_ctx.author,
            ts=151,
            is_resume=is_resume,
        )

        captured_options = {}

        def capture_init(
            self: discord.FFmpegOpusAudio,
            url: str,
            *,
            executable: str,
            before_options: Optional[str],
            options: Optional[str],
            codec: Optional[str] = None,
            bitrate: Optional[int] = None,
        ) -> None:
            noop_ffmpeg_init(self)
            captured_options["before_options"] = before_options

        with (
            patch("src.youtube._ytdlp_extract", return_value=fake_data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(qobj, channel)

        channel.send.assert_not_awaited()
        assert "-ss 151" in captured_options["before_options"]


class TestPotProviderCompatibility:
    """The bgutil PO-token plugin against the yt-dlp actually installed.

    Nothing else can catch this pair drifting. `bgutil-ytdlp-pot-provider` declares NO
    `Requires-Dist` on yt-dlp at all, so neither Poetry nor pip can detect a mismatch,
    and CLAUDE.md rule 6a's hand check covers plugin <-> sidecar IMAGE, not plugin <->
    host library. A nightly yt-dlp is exactly what moves the plugin API, and the symptom
    is YouTube playback failing in production rather than a red build.
    """

    def test_bgutil_providers_register_with_the_installed_yt_dlp(self) -> None:
        from yt_dlp.YoutubeDL import YoutubeDL

        YoutubeDL({"quiet": True})  # triggers plugin discovery
        from yt_dlp.extractor.youtube.pot._registry import _pot_providers

        registered = set(_pot_providers.value)
        assert "BgUtilHTTP" in registered, (
            f"bgutil PO-token provider did not register: {sorted(registered)}. "
            "The plugin and this yt-dlp disagree; PO-token minting is down, which "
            "surfaces as YouTube playback failures, not as a build error."
        )

    def test_extractor_args_name_no_client(self) -> None:
        """The strategy is to track yt-dlp's own default, so this config must keep
        naming none. A hardcoded client here would pin the bot to one nobody upstream
        is defending — the failure the client-strategy comment exists to prevent."""
        clients = _EXTRACTOR_ARGS["youtube"]["player_client"]
        assert clients[0] == "default"
        assert not [c for c in clients if not c.startswith("-") and c != "default"]

    def test_extractor_args_subtract_tv_samsung(self) -> None:
        """tv_samsung leads yt-dlp's default, and its URLs 403 until the info-dict's
        `available_at`. The probe and ffmpeg fetch the moment extraction returns, so
        a tv_samsung serve fails the song; removing this exclusion needs the bot to
        wait out `available_at` first."""
        assert "-tv_samsung" in _EXTRACTOR_ARGS["youtube"]["player_client"]

    def test_tab_extractions_skip_the_homepage_fetch(self) -> None:
        """Without this every search and playlist extraction opens by downloading the
        878 KB youtube.com homepage — 0.35s of a 1.00s flat search — for a ytcfg only
        cookie-authenticated playlists read. The key is `youtubetab`, which
        youtube:search and youtube:tab both read; under `youtube` it does nothing."""
        assert _EXTRACTOR_ARGS["youtubetab"]["skip"] == ["webpage"]


class TestProcessBoundaryContract:
    """Everything that must survive being pickled to a worker process.

    The suite runs extraction on an in-process ThreadPoolExecutor (see conftest), so
    nothing else exercises the pickling production performs on every submit. These
    assert the contract directly, in microseconds; the expensive half is
    TestRealWorkerProcess in tests/test_ytdlp_pool.py. What they catch: an
    unpicklable value in an opts profile (a logger, a session, a lambda), or a
    submitted top-level function becoming a closure or bound method — each breaks
    every extraction in production while a green suite says nothing."""

    @pytest.mark.parametrize(
        "name,opts",
        [
            ("stream", _YTDL_STREAM_OPTS),
            ("search", _YTDL_STREAM_SEARCH_OPTS),
            ("playlist", _YTDL_PLAYLIST_OPTS),
        ],
    )
    def test_opts_profile_survives_a_round_trip(
        self, name: str, opts: dict[str, Any]
    ) -> None:
        """Every profile is an argument to _ytdlp_extract, so it is pickled per call.
        Round-tripped, not just dumped: a value that serialises but cannot
        reconstruct fails only in the worker, as an opaque BrokenProcessPool."""
        restored = pickle.loads(pickle.dumps(opts))
        assert restored.keys() == opts.keys(), f"{name} profile lost keys"

    def test_extract_worker_is_picklable_by_reference(self) -> None:
        """_ytdlp_extract is pickled by qualified name, not by value — so it must stay
        a module-level function. `is` rather than `==`: pickle resolves the name on the
        far side, and only a real module-level lookup round-trips to the same object."""
        assert pickle.loads(pickle.dumps(_ytdlp_extract)) is _ytdlp_extract

    def test_warm_worker_is_picklable_by_reference(self) -> None:
        """prewarm() submits it to every worker, so it is pickled by qualified name
        and must stay a module-level function."""
        assert pickle.loads(pickle.dumps(warm_worker)) is warm_worker

    def test_worker_logging_initializer_is_picklable_by_reference(self) -> None:
        """ProcessPoolExecutor pickles `initializer` to every worker, so a closure or
        bound method here breaks pool construction rather than one extraction. The
        initializer is `_worker_init`, not configure_worker_logging itself; asserting
        the wrong one passes while missing the real contract."""
        from src.ytdlp_pool import _worker_init

        assert pickle.loads(pickle.dumps(_worker_init)) is _worker_init
        # the function it delegates to must survive the boundary too
        assert (
            pickle.loads(pickle.dumps(configure_worker_logging))
            is configure_worker_logging
        )


def _realistic_raw_info(**overrides: Any) -> dict[str, Any]:
    """A process=True-shaped info dict carrying what a flat _fake_ytdl_data() never
    has: a genuinely unpicklable live object, a LazyList format ladder, and the large
    collections no caller reads — what _ytdlp_extract must not return as-is."""
    from yt_dlp.utils import LazyList

    base: dict[str, Any] = {
        "url": f"https://r2.googlevideo.com/stream?expire={int(time.time()) + 7200}",
        "webpage_url": "https://www.youtube.com/watch?v=test",
        "title": "Test Song",
        "duration": 180,
        "uploader": "Test Channel",
        "thumbnail": "https://img.yt.com/test.jpg",
        "abr": 128,
        "asr": 44100,
        "acodec": "opus",
        "audio_channels": 2,
        "format_id": "251",
        "protocol": "https",
        "vcodec": "none",
        # A LazyList of format dicts — what yt-dlp stores `formats` as; sanitize_info
        # must materialise it to a plain list before it can cross the boundary.
        "formats": LazyList(iter([{"format_id": "251", "url": "https://x"}])),
        "thumbnails": [{"url": "https://img/1.jpg"}, {"url": "https://img/2.jpg"}],
        "automatic_captions": {"en": [{"url": "https://c"}]},
        "heatmap": [{"start_time": 0.0, "value": 1.0}],
        # A live, genuinely-unpicklable object under a private key — a lock stands in
        # for the loggers/tracebacks/callables a real info-dict carries. This is what
        # makes the raw dict impossible to ship back untouched.
        "__lock": threading.Lock(),
    }
    base.update(overrides)
    return base


def _audio_ladder() -> list[dict[str, Any]]:
    """A YouTube format list shaped the way a real one is: sorted worst→best, and
    carrying every kind of entry a naive audio filter would wrongly admit —
    storyboards (audio-less but `vcodec: none`), a DRC variant, a dubbed track, and
    the video-only rungs."""
    return [
        {"format_id": "sb0", "url": "https://sb", "vcodec": "none", "acodec": "none"},
        _fmt("139", "mp4a.40.5", 49.0, 22050),
        _fmt("249", "opus", 46.0, 48000),
        _fmt("251-drc", "opus", 129.0, 48000),
        _fmt("251-1", "opus", 129.0, 48000, language="es"),
        _fmt("140", "mp4a.40.2", 130.0, 44100),
        _fmt("251", "opus", 129.0, 48000, language="en"),
        {"format_id": "137", "url": "https://137", "vcodec": "avc1", "acodec": "none"},
    ]


def _fmt(
    format_id: str, acodec: str, abr: float, asr: int, **extra: Any
) -> dict[str, Any]:
    """One audio-only format, with the expire param _stream_url_ttl needs to consider
    the URL cacheable."""
    return {
        "format_id": format_id,
        "url": f"https://r2.googlevideo.com/{format_id}?expire={int(time.time()) + 7200}",
        "vcodec": "none",
        "acodec": acodec,
        "abr": abr,
        "asr": asr,
        "protocol": "https",
        "audio_channels": 2,
        **extra,
    }


class TestAudioCandidateMining:
    """The fallback ladder is mined in the worker because _slim_info drops `formats` —
    after that the alternative URLs exist nowhere, which is why one dead URL used to
    cost the whole song."""

    def _mine(self, **overrides: Any) -> list[dict[str, Any]]:
        fields: dict[str, Any] = {
            "formats": _audio_ladder(),
            "format_id": "251",
            "language": "en",
            **overrides,
        }
        return cast(
            list[dict[str, Any]], _mine_audio_candidates(_realistic_raw_info(**fields))
        )

    def test_keeps_the_top_rungs_best_first(self) -> None:
        """yt-dlp sorts worst→best, so the ladder is walked in reverse. What is KEPT
        is the alternatives behind the selection — 251 is the selection here, and it
        is not stored because _candidate_ladder synthesizes it from the top level."""
        assert [c["format_id"] for c in self._mine()] == ["140", "249"]

    def test_the_selected_format_is_never_stored_twice(self) -> None:
        """Rung 0 is the selected format, and it already exists at the top level of
        the dict this list rides on. Storing it again duplicated a ~1.1 KB signed URL
        byte for byte — and made "rung 0 is the selection" an invariant to maintain
        rather than one that cannot be violated."""
        assert "251" not in [c["format_id"] for c in self._mine()]

    def test_the_selection_is_dropped_wherever_the_sort_put_it(self) -> None:
        """The selected format is excluded even when it is not the best-sorted one,
        so it cannot reappear as its own fallback."""
        assert [c["format_id"] for c in self._mine(format_id="140")] == ["251", "249"]

    def test_storyboards_and_drc_and_dubs_are_excluded(self) -> None:
        """Storyboards carry `vcodec: none` too (the acodec test is what removes
        them); a `-drc` variant or a foreign-language dub would silently change what
        the song sounds like."""
        ids = [c["format_id"] for c in self._mine()]
        assert "sb0" not in ids and "137" not in ids
        assert "251-drc" not in ids and "251-1" not in ids

    def test_a_storyboard_is_excluded_by_the_filter_and_not_by_the_cap(self) -> None:
        """Deliberately fewer real audio formats than _STREAM_CANDIDATES, so the slice
        cannot be what drops the storyboard — only the acodec test can.

        yt-dlp writes the STRING "none" here, not None, so narrowing that check to an
        identity test against None removes the only branch that ever fires in
        production. A storyboard promoted as audio would probe 200 (it is a real
        JPEG mosaic) and be served to the voice channel as the song.
        """
        candidates = self._mine(
            formats=[
                {
                    "format_id": "sb0",
                    "url": "https://sb0",
                    "vcodec": "none",
                    "acodec": "none",
                },
                {
                    "format_id": "sb1",
                    "url": "https://sb1",
                    "vcodec": "none",
                    "acodec": "none",
                },
                _fmt("249", "opus", 46.0, 48000),
                _fmt("251", "opus", 129.0, 48000),
            ],
            language=None,
        )
        # 251 is the selection, so 249 is the only alternative — and the storyboards
        # can only have been removed by the acodec test, not by the cap.
        assert [c["format_id"] for c in candidates] == ["249"]
        assert len(candidates) < _STREAM_CANDIDATES - 1

    def test_language_less_formats_survive_a_language_selection(self) -> None:
        """Absent language means "the only track", not "a different one"."""
        assert "140" in [c["format_id"] for c in self._mine()]

    def test_muxed_selection_gets_no_alternatives(self) -> None:
        """The muxed rung already means the audio-only path is degraded; walking
        sideways across muxed formats is not a recovery worth having. It still plays,
        via the rung 0 _candidate_ladder synthesizes from the top level."""
        assert self._mine(format_id="18", vcodec="avc1.42001E") == []

    def test_no_format_list_mines_nothing(self) -> None:
        """extract_flat playlist entries carry no formats and no stream URL."""
        assert _mine_audio_candidates({"url": "https://x", "title": "t"}) == []
        assert _mine_audio_candidates({"formats": _audio_ladder()}) == []

    def test_candidates_are_capped(self) -> None:
        assert len(self._mine()) <= _STREAM_CANDIDATES

    def test_a_field_the_format_lacks_stays_absent(self) -> None:
        """Absent must not become None. A candidate promotes wholesale via
        data.update(), so a fabricated `asr: None` would overwrite the real
        top-level value with nothing — contradicting YTDLVideoInfo's non-optional
        types and making the NP footer advertise a sample rate the stream lacks.

        Asserting on the KEYS, because an all-None candidate satisfies a
        set-equality check against _CANDIDATE_FIELDS just as well as a full one.
        """
        sparse = _fmt("249", "opus", 46.0, 48000)
        del sparse["asr"]
        del sparse["abr"]
        candidates = self._mine(
            formats=[sparse, _fmt("251", "opus", 129.0, 48000)],
            format_id="251",
            language=None,
        )

        assert "asr" not in candidates[0]
        assert "abr" not in candidates[0]
        assert candidates[0]["format_id"] == "249"

    def test_only_the_candidate_fields_are_carried(self) -> None:
        """A candidate promotes wholesale onto the info-dict, so a stray key here
        would overwrite a top-level field with a per-format one. Every candidate field
        is also a cached field, or a promotion would not survive the round trip."""
        assert set(self._mine()[0]) == set(_CANDIDATE_FIELDS)
        assert set(_CANDIDATE_FIELDS) <= set(_STREAM_CACHE_FIELDS)


class TestSearchEntryPicker:
    """One rule, two callers: yt_source picks the entry to play and `just
    ytdl-formats` reports on it. Two copies would drift, and the diagnostic built to
    answer "what would the bot play?" would then answer for a different song."""

    def test_an_entry_with_a_stream_url_wins(self) -> None:
        entries = [
            {"_type": "url", "id": "a"},
            {"_type": "video", "id": "b", "url": "https://b"},
        ]
        chosen = select_search_entry(cast(Any, entries))
        assert chosen is not None and chosen.get("id") == "b"

    def test_the_first_non_playlist_entry_is_the_fallback(self) -> None:
        """No entry carries a URL — an unrecognised shape still plays rather than
        failing outright, which is why this is not `next(..., None)`."""
        entries = [
            {"_type": "playlist", "id": "p"},
            {"_type": "video", "id": "a"},
            {"_type": "video", "id": "b"},
        ]
        chosen = select_search_entry(cast(Any, entries))
        assert chosen is not None and chosen.get("id") == "a"

    def test_nothing_playable_is_none_not_an_index_error(self) -> None:
        """An all-playlist result used to IndexError inside the diagnostic."""
        assert select_search_entry(cast(Any, [{"_type": "playlist"}, None])) is None

    # "Shape of You" as YouTube answers it: the music video first, two re-uploads
    # of the album master behind it. Spotify says 233 s.
    _SHAPE_OF_YOU = [
        {"_type": "video", "id": "video", "duration": 264, "url": "https://v"},
        {"_type": "video", "id": "lyrics-a", "duration": 232},
        {"_type": "video", "id": "lyrics-b", "duration": 234, "url": "https://b"},
    ]

    def test_a_known_length_beats_youtubes_ranking(self) -> None:
        """The music video leads the result and is 31 s long in dialogue. Both
        re-uploads tie on |delta| = 1, so the tie-break is the existing rule — the
        first entry carrying a URL."""
        chosen = select_search_entry(
            cast(Any, self._SHAPE_OF_YOU), expected_duration=233
        )
        assert chosen is not None and chosen.get("id") == "lyrics-b"

    def test_without_a_length_the_ranking_stands(self) -> None:
        chosen = select_search_entry(cast(Any, self._SHAPE_OF_YOU))
        assert chosen is not None and chosen.get("id") == "video"

    def test_an_entry_outside_the_tie_window_loses_to_a_closer_one(self) -> None:
        entries = [
            {"_type": "video", "id": "far", "duration": 264, "url": "https://far"},
            {"_type": "video", "id": "near", "duration": 230, "url": "https://near"},
        ]
        chosen = select_search_entry(cast(Any, entries), expected_duration=233)
        assert chosen is not None and chosen.get("id") == "near"

    def test_entries_with_no_length_are_out_of_the_comparison(self) -> None:
        entries = [
            {"_type": "video", "id": "unknown", "url": "https://u"},
            {"_type": "video", "id": "known", "duration": 233, "url": "https://k"},
        ]
        chosen = select_search_entry(cast(Any, entries), expected_duration=233)
        assert chosen is not None and chosen.get("id") == "known"

    def test_a_result_where_nothing_carries_a_length_still_plays(self) -> None:
        """A live entry, or an extractor that reports none: the length cannot
        choose, so the ranking does rather than the search failing."""
        entries = [
            {"_type": "video", "id": "a", "url": "https://a"},
            {"_type": "video", "id": "b", "url": "https://b"},
        ]
        chosen = select_search_entry(cast(Any, entries), expected_duration=233)
        assert chosen is not None and chosen.get("id") == "a"

    def test_the_tie_window_leaves_the_ranking_in_charge_of_a_near_miss(self) -> None:
        """What `_DURATION_TIE_SECS` is FOR: a few seconds of arithmetic must not
        override YouTube's own ranking, because a master and its remaster differ by
        more than the ranking does. Here the ranked entry is 4 s out and the one
        behind it is exact, and the ranked one still wins — narrowing the window to
        an exact match would silently change which recording plays."""
        entries = [
            {"_type": "video", "id": "ranked", "duration": 237, "url": "https://r"},
            {"_type": "video", "id": "exact", "duration": 233, "url": "https://e"},
        ]
        assert youtube._DURATION_TIE_SECS == 5
        chosen = select_search_entry(cast(Any, entries), expected_duration=233)
        assert chosen is not None and chosen.get("id") == "ranked"


class TestSearchTerms:
    """Which terms one ask resolves through, in order. The ISRC finds the album
    recording where a title finds the music video; the widening that lets a length
    choose is flat-only, because a processed search extracts every entry."""

    def test_an_isrc_leads_and_the_title_follows(self) -> None:
        assert _search_terms(
            "ytsearch:Shape of You Ed Sheeran",
            isrc="GBAHS1600463",
            expected_duration=None,
            flat=False,
        ) == [
            ("isrc", 'ytsearch:"GBAHS1600463"'),
            ("title", "ytsearch:Shape of You Ed Sheeran"),
        ]

    def test_without_an_isrc_the_title_is_the_only_term(self) -> None:
        assert _search_terms(
            "ytsearch:a song", isrc=None, expected_duration=None, flat=False
        ) == [("title", "ytsearch:a song")]

    def test_a_known_length_widens_the_flat_search(self) -> None:
        """One search POST answers with three results for what one costs; a
        PROCESSED one would extract all three."""
        assert _search_terms(
            "ytsearch:a song", isrc=None, expected_duration=200, flat=True
        ) == [("title_matched", "ytsearch3:a song")]

    def test_the_processed_path_keeps_one_result(self) -> None:
        assert _search_terms(
            "ytsearch:a song", isrc=None, expected_duration=200, flat=False
        ) == [("title", "ytsearch:a song")]

    def test_a_link_is_never_widened(self) -> None:
        """`ytsearch3:https://...` is a search for the text of a URL."""
        link = "https://www.youtube.com/watch?v=abc"
        assert _search_terms(link, isrc=None, expected_duration=200, flat=True) == [
            ("title", link)
        ]

    def test_an_unprefixed_term_is_widened_too(self) -> None:
        """A Spotify track link resolves through a bare term — `default_search`
        makes it a search — so the prefix has to be added, not replaced."""
        assert _search_terms(
            "Shape of You Ed Sheeran", isrc=None, expected_duration=233, flat=True
        ) == [("title_matched", "ytsearch3:Shape of You Ed Sheeran")]


class TestFlatEntryMapper:
    """_queue_object_from_flat_entry turns one search entry into a queue card, or
    declines. A None sends the query down the full path, so every refusal costs one
    wasted flat call and nothing else — which is why the bar for accepting is high."""

    @staticmethod
    def _entry(**overrides: Any) -> Any:
        entry: dict[str, Any] = {
            "id": "djV11Xbc914",
            "title": "a-ha - Take On Me",
            "url": "https://www.youtube.com/watch?v=djV11Xbc914",
            "duration": 244,
            "uploader": "a-ha",
            "thumbnail": "https://i.ytimg.com/vi/x/hq720.jpg",
        }
        entry.update(overrides)
        return entry

    def _map(self, mock_ctx: MagicMock, **overrides: Any) -> Optional[QueueObject]:
        return _queue_object_from_flat_entry(
            self._entry(**overrides),
            mock_ctx.author,
            query_source="search",
            **_ANALYTICS,
            user_input="take on me",
            source_id="",
            collection_id="",
        )

    def test_maps_a_plain_result(self, mock_ctx: MagicMock) -> None:
        qobj = self._map(mock_ctx)
        assert qobj is not None
        assert qobj.title == "a-ha - Take On Me"
        assert qobj.duration == 244
        assert qobj.uploader == "a-ha"
        assert qobj.thumbnail == "https://i.ytimg.com/vi/x/hq720.jpg"
        assert qobj.user_input == "take on me"
        assert qobj.query_source == "search"
        assert ask_of(qobj) == _ANALYTICS

    def test_webpage_url_is_derived_from_the_id_not_read_from_url(
        self, mock_ctx: MagicMock
    ) -> None:
        """The flat and full paths must agree on this string by construction: it is
        the stream-cache key, what -remove matches, and part of play_history's dedup
        tuple. `url` is whatever the renderer supplied."""
        qobj = self._map(mock_ctx, url="https://youtu.be/djV11Xbc914?si=abc")
        assert qobj is not None
        assert qobj.webpage_url == "https://www.youtube.com/watch?v=djV11Xbc914"

    def test_ts_is_a_parameter_never_read_off_the_entry(
        self, mock_ctx: MagicMock
    ) -> None:
        """A playback offset belongs to the request, not to the video."""
        qobj = _queue_object_from_flat_entry(
            self._entry(),
            mock_ctx.author,
            query_source="search",
            **_ANALYTICS,
            user_input=None,
            ts=42,
            source_id="",
            collection_id="",
        )
        assert qobj is not None and qobj.ts == 42

    def test_uploader_falls_back_to_channel(self, mock_ctx: MagicMock) -> None:
        qobj = self._map(mock_ctx, uploader=None, channel="a-ha - Topic")
        assert qobj is not None and qobj.uploader == "a-ha - Topic"

    def test_no_id_declines(self, mock_ctx: MagicMock) -> None:
        assert self._map(mock_ctx, id=None) is None

    def test_a_live_entry_declines(self, mock_ctx: MagicMock) -> None:
        """Live is refused on live_status alone, not on the missing duration that
        usually accompanies it: a renderer that reports both would otherwise queue a
        stream whose "length" is whatever it has run for so far."""
        assert self._map(mock_ctx, live_status="is_live") is None
        assert self._map(mock_ctx, duration=None, live_status="is_live") is None

    def test_an_upcoming_entry_declines(self, mock_ctx: MagicMock) -> None:
        """A premiere has a duration and nothing to stream yet."""
        assert self._map(mock_ctx, live_status="is_upcoming") is None

    def test_a_duration_less_entry_declines(self, mock_ctx: MagicMock) -> None:
        """Every ytdl:source entry the flat path writes must have a duration, the
        same contract the full path's cache writes keep."""
        assert self._map(mock_ctx, duration=None) is None

    def test_a_processed_entry_declines_and_warns(
        self, mock_ctx: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A processed entry reaching the flat mapper means the single-flight key
        stopped separating profiles, and its `url` is a CDN address. Refusing is the
        cheap failure; persisting it would put a googlevideo URL in play_history."""
        with caplog.at_level(logging.WARNING):
            assert self._map(mock_ctx, format_id="251") is None
        assert "processed entry" in caplog.text


class TestFlatYtSource:
    """yt_source(flat=True): the search half of the play path, answered from one
    search POST with no watch page and no stream URL."""

    async def test_extracts_flat_and_writes_only_the_source_cache(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        flat = {
            "_type": "playlist",
            "entries": [
                {
                    "id": "abc123",
                    "title": "Flat Song",
                    "url": "https://www.youtube.com/watch?v=abc123",
                    "duration": 200,
                    "uploader": "Chan",
                    "thumbnail": "https://img/hq720.jpg",
                }
            ],
        }
        with patch("src.youtube._ytdlp_extract", return_value=flat) as mock_extract:
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:flat song",
                redis=fake_redis,
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                flat=True,
                source_id="",
                collection_id="",
            )

        mock_extract.assert_called_once()
        req = mock_extract.call_args[0][0]
        assert req.opts is _YTDL_FLAT_SEARCH_OPTS
        assert req.process is True
        assert qobj.webpage_url == "https://www.youtube.com/watch?v=abc123"
        # Derived from `id`, not read from the entry's own `url` — which the fixture
        # sets to a CDN address, the shape a processed entry carries.
        assert "googlevideo" not in qobj.webpage_url
        cached = await fake_redis.get("ytdl:source:ytsearch:flat song")
        assert cached is not None
        entry = json.loads(cached)
        assert entry.pop("cached_at") == pytest.approx(time.time(), abs=60)
        assert entry == {
            "webpage_url": "https://www.youtube.com/watch?v=abc123",
            "title": "Flat Song",
            "duration": 200,
            "uploader": "Chan",
            "thumbnail": "https://img/hq720.jpg",
        }
        # No stream URL exists yet — the song's prefetch is what extracts it.
        assert await fake_redis.keys("ytdl:stream:*") == []

    def test_the_flat_opts_carry_a_default_search(self) -> None:
        """A Spotify track reaches yt_source as a bare title — `Take On Me a-ha`, no
        `ytsearch:` prefix, because this code generated it rather than a user typing
        it. Without default_search yt-dlp reads that as a URL and refuses it."""
        assert _YTDL_FLAT_SEARCH_OPTS["default_search"] == "auto"
        assert _YTDL_FLAT_SEARCH_OPTS["extract_flat"] == "in_playlist"

    async def test_a_warm_source_cache_still_short_circuits(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The cache read comes first in either mode: a query anyone ran in the last
        hour costs no yt-dlp call at all, which is faster than any flat extraction."""
        await fake_redis.set(
            "ytdl:source:ytsearch:warm",
            wire.dumps({"webpage_url": "https://yt.com/v=w", "title": "Warm"}),
            ex=3600,
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:warm",
                redis=fake_redis,
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                flat=True,
                source_id="",
                collection_id="",
            )
        mock_extract.assert_not_called()
        assert qobj.title == "Warm"

    async def test_an_unmappable_entry_falls_back_to_the_full_path(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """A live first result behaves exactly as it does with flat=False: two pool
        calls, the second one the full extraction, and the same QueueObject."""
        live = {
            "_type": "playlist",
            "entries": [
                {
                    "id": "lofi",
                    "title": "lofi radio",
                    "duration": None,
                    "live_status": "is_live",
                }
            ],
        }
        full = _fake_ytdl_data(webpage_url="https://yt.com/v=lofi", title="lofi radio")
        with patch(
            "src.youtube._ytdlp_extract", side_effect=[live, full]
        ) as mock_extract:
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:lofi radio",
                redis=fake_redis,
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                flat=True,
                source_id="",
                collection_id="",
            )

        assert mock_extract.call_count == 2
        assert mock_extract.call_args_list[0][0][0].opts is _YTDL_FLAT_SEARCH_OPTS
        assert mock_extract.call_args_list[1][0][0].opts is _YTDL_STREAM_SEARCH_OPTS
        assert qobj.webpage_url == "https://yt.com/v=lofi"
        # The full path warms the stream cache, as it does for every link — behind
        # the reply, so the assertion settles the warm first.
        await _settle_stream_warms()
        assert await fake_redis.keys("ytdl:stream:*") != []

    async def test_a_flat_and_a_full_resolve_of_one_query_do_not_share_a_job(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The single-flight key carries the profile, so concurrent callers wanting
        different shapes each get their own extraction with their own opts."""
        gate = asyncio.Event()
        seen: list[Any] = []

        async def _slow(request: Any) -> Any:
            seen.append(request.opts)
            await gate.wait()
            if request.opts is _YTDL_FLAT_SEARCH_OPTS:
                return {
                    "_type": "playlist",
                    "entries": [{"id": "shared", "title": "Shared", "duration": 10}],
                }
            return _fake_ytdl_data(webpage_url="https://yt.com/v=shared")

        kwargs: dict[str, Any] = dict(
            query_source="search",
            **_ANALYTICS,
            user_input=None,
            source_id="",
            collection_id="",
        )
        with patch("src.youtube._run_extract", new=_slow):
            tasks = [
                asyncio.create_task(
                    YTDL.yt_source(
                        mock_ctx.author,
                        "ytsearch:shared",
                        redis=fake_redis,
                        flat=flat,
                        **kwargs,
                    )
                )
                for flat in (True, False)
            ]
            await asyncio.sleep(0.05)
            gate.set()
            flat_qobj, full_qobj = await asyncio.gather(*tasks)

        assert set(map(id, seen)) == {
            id(_YTDL_FLAT_SEARCH_OPTS),
            id(_YTDL_STREAM_SEARCH_OPTS),
        }
        # Each caller got its own shape. Sharing one job would hand the full caller a
        # flat dict (no webpage_url) or the flat caller a CDN url as identity.
        assert flat_qobj.webpage_url == "https://www.youtube.com/watch?v=shared"
        assert full_qobj.webpage_url == "https://yt.com/v=shared"

    async def test_an_unsupported_url_fails_identically_on_the_flat_path(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """Both profiles route through one except clause, so the message a user sees
        for a site yt-dlp will not take cannot drift between them."""
        from src.youtube import ExtractionError

        err = ExtractionError("ERROR: Unsupported URL", unsupported=True)
        with patch("src.youtube._ytdlp_extract", side_effect=err):
            with pytest.raises(Exception, match="isn't from a site I can play"):
                await YTDL.yt_source(
                    mock_ctx.author,
                    "https://nope.example/x",
                    redis=fake_redis,
                    query_source="nope.example",
                    **_ANALYTICS,
                    user_input=None,
                    flat=True,
                    source_id="",
                    collection_id="",
                )

    async def test_a_flat_resolved_song_still_streams(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The property that survives to playback: a QueueObject the flat path built
        carries no stream URL, and yt_stream extracts one with the stream opts."""
        flat = {
            "_type": "playlist",
            "entries": [
                {
                    "id": "play1",
                    "title": "Playable",
                    "duration": 100,
                    "uploader": "Chan",
                }
            ],
        }
        with patch("src.youtube._ytdlp_extract", return_value=flat):
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "ytsearch:playable",
                redis=fake_redis,
                query_source="search",
                **_ANALYTICS,
                user_input=None,
                flat=True,
                source_id="",
                collection_id="",
            )

        stream = _fake_ytdl_data(
            webpage_url="https://www.youtube.com/watch?v=play1", title="Playable"
        )
        channel = AsyncMock(spec=discord.TextChannel)
        with (
            patch("src.youtube._ytdlp_extract", return_value=stream) as mock_extract,
            patch.object(discord.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init),
        ):
            song = await YTDL.yt_stream(qobj, channel, redis=fake_redis)

        assert mock_extract.call_args[0][0].opts is _YTDL_STREAM_OPTS
        assert song.title == "Playable"


class TestTheStreamWarmIsSharedNotAwaited:
    """yt_source starts the stream-cache warm from the extraction it already paid for
    and returns without waiting for the probe behind it. Everything that reads that
    cache joins the same job, so the reply gets faster and nothing extracts twice."""

    async def test_yt_source_returns_before_the_probe_finishes(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The probe is a network round trip bounded only by its timeout, and the
        reply needs identity, not a probed URL."""
        release = asyncio.Event()

        async def _stalled_probe(_url: str) -> StreamProbe:
            await release.wait()
            return StreamProbe.PLAYABLE

        playable_urls.side_effect = _stalled_probe
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=slowprobe")
        with patch("src.youtube._ytdlp_extract", return_value=data):
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "slow probe search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        assert qobj.webpage_url == "https://yt.com/v=slowprobe"
        warm = youtube._INFLIGHT_STREAM_WARMS["ytdl:stream:https://yt.com/v=slowprobe"]
        assert not warm.done()
        release.set()
        await _settle_stream_warms()
        assert await fake_redis.get("ytdl:stream:https://yt.com/v=slowprobe")

    async def test_the_prefetch_joins_the_warm_instead_of_extracting_again(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """The regression this guards: with the warm unawaited, an enqueue-time
        prefetch that read the cache directly would miss and pay a second full
        extraction of the URL the warm is about to write."""
        release = asyncio.Event()

        async def _stalled_probe(_url: str) -> StreamProbe:
            await release.wait()
            return StreamProbe.PLAYABLE

        playable_urls.side_effect = _stalled_probe
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=joined")
        with patch("src.youtube._ytdlp_extract", return_value=data):
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "joined search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        with patch("src.youtube._ytdlp_extract") as mock_extract:
            prefetch = asyncio.ensure_future(
                YTDL.prefetch_stream(qobj, redis=fake_redis)
            )
            for _ in range(3):
                await asyncio.sleep(0)
            assert not prefetch.done()  # parked on the warm, not extracting
            release.set()
            assert await prefetch is not None
        mock_extract.assert_not_called()

    async def test_the_warm_records_onto_a_span_that_is_still_open(
        self, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """yt_source does not await the warm, so the resolve's span has ended by
        the time the probe answers, and an ended span drops the serving format and
        the probe verdict (103 warnings in one day of production logs)."""
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")
        release = asyncio.Event()

        async def _slow_probe(_url: str) -> StreamProbe:
            await release.wait()
            return StreamProbe.PLAYABLE

        playable_urls.side_effect = _slow_probe
        data = cast(Any, _fake_ytdl_data(webpage_url="https://yt.com/v=spanned"))
        with patch.object(youtube, "_tracer", tracer):
            with tracer.start_as_current_span("ytdl.yt_source"):
                warm = youtube._start_stream_warm(
                    fake_redis, "ytdl:stream:https://yt.com/v=spanned", data
                )
            release.set()
            assert await warm is StreamProbe.PLAYABLE

        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert "ytdl.stream_probe" not in (spans["ytdl.yt_source"].attributes or {})
        warm_span = spans["ytdl.stream_warm"]
        assert (warm_span.attributes or {})["ytdl.stream_probe"] == "playable"
        resolve_context = spans["ytdl.yt_source"].context
        assert warm_span.parent is not None and resolve_context is not None
        assert warm_span.parent.span_id == resolve_context.span_id

    async def test_a_cancelled_joiner_leaves_the_warm_running(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Every bulk queue mutation cancels a prefetch, and the warm is shared."""
        release = asyncio.Event()

        async def _stalled_probe(_url: str) -> StreamProbe:
            await release.wait()
            return StreamProbe.PLAYABLE

        playable_urls.side_effect = _stalled_probe
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=cancelled")
        cache_key = "ytdl:stream:https://yt.com/v=cancelled"
        with patch("src.youtube._ytdlp_extract", return_value=data):
            qobj = await YTDL.yt_source(
                mock_ctx.author,
                "cancelled search",
                redis=fake_redis,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=None,
                source_id="",
                collection_id="",
            )

        prefetch = asyncio.ensure_future(YTDL.prefetch_stream(qobj, redis=fake_redis))
        for _ in range(3):
            await asyncio.sleep(0)
        prefetch.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await prefetch

        assert not youtube._INFLIGHT_STREAM_WARMS[cache_key].cancelled()
        release.set()
        await _settle_stream_warms()
        assert await fake_redis.get(cache_key)

    async def test_two_warms_of_one_url_are_one_job(
        self, fake_redis: aioredis.Redis
    ) -> None:
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=once")
        first = youtube._start_stream_warm(fake_redis, "ytdl:stream:once", data)
        second = youtube._start_stream_warm(fake_redis, "ytdl:stream:once", data)
        assert first is second
        await _settle_stream_warms()


class TestProbeReuse:
    """A URL confirmed playable seconds ago is not re-probed at play time."""

    def test_only_a_stamped_entry_inside_the_window_reuses_the_verdict(self) -> None:
        assert not youtube._probe_is_recent(_fake_ytdl_data())
        assert youtube._probe_is_recent(_fake_ytdl_data(probed_at=time.time()))
        assert not youtube._probe_is_recent(
            _fake_ytdl_data(probed_at=time.time() - youtube._PROBE_REUSE_SECS - 1)
        )

    async def test_an_unconfirmed_entry_is_never_stamped(
        self, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """Only a PLAYABLE verdict earns the skip — an unconfirmed URL was never
        confirmed by anything."""
        playable_urls.return_value = StreamProbe.UNCONFIRMED
        data = _fake_ytdl_data(webpage_url="https://yt.com/v=unconf")
        await youtube._probe_and_cache(fake_redis, "ytdl:stream:unconf", data)
        cached = json.loads(await fake_redis.get("ytdl:stream:unconf") or b"{}")
        assert "probed_at" not in cached

    async def test_a_recent_cache_hit_skips_the_play_time_probe(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=recent",
            title="Recent",
            requester=mock_ctx.author,
        )
        cached = _fake_ytdl_data(
            webpage_url="https://yt.com/v=recent", probed_at=time.time()
        )
        await fake_redis.set("ytdl:stream:https://yt.com/v=recent", wire.dumps(cached))
        resolved = await YTDL._resolve_playable_stream(qobj, fake_redis)
        assert resolved["webpage_url"] == "https://yt.com/v=recent"
        playable_urls.assert_not_awaited()

    async def test_a_format_that_failed_a_play_is_not_served_from_a_recent_verdict(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        """A retry invalidates its entry, but a warm can rewrite it before the retry
        resolves. The stamp says the URL answered a probe; the play says the format
        produced no audio, and the play is what the retry is acting on."""
        qobj = QueueObject(
            webpage_url="https://yt.com/v=burned",
            title="Burned",
            requester=mock_ctx.author,
            failed_format_ids=frozenset({"251"}),
        )
        cached = _fake_ytdl_data(
            webpage_url="https://yt.com/v=burned",
            format_id="251",
            probed_at=time.time(),
        )
        await fake_redis.set("ytdl:stream:https://yt.com/v=burned", wire.dumps(cached))
        await YTDL._resolve_playable_stream(qobj, fake_redis)
        playable_urls.assert_awaited()

    async def test_a_stale_stamp_is_probed_as_before(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, playable_urls: AsyncMock
    ) -> None:
        qobj = QueueObject(
            webpage_url="https://yt.com/v=old", title="Old", requester=mock_ctx.author
        )
        cached = _fake_ytdl_data(
            webpage_url="https://yt.com/v=old",
            probed_at=time.time() - youtube._PROBE_REUSE_SECS - 1,
        )
        await fake_redis.set("ytdl:stream:https://yt.com/v=old", wire.dumps(cached))
        await YTDL._resolve_playable_stream(qobj, fake_redis)
        playable_urls.assert_awaited_once()


class TestSourceCacheKey:
    """A query's ytdl:source key. Case folding is what makes "Destiny" and "destiny "
    one entry; a URL is what it must never be applied to."""

    def test_a_search_folds_case_and_whitespace(self) -> None:
        assert _source_cache_key("  Destiny ") == _source_cache_key("destiny")

    def test_a_url_keeps_its_case(self) -> None:
        """YouTube video ids are case-sensitive. Folded, `?v=aBcDeF` and `?v=AbCdEf`
        share one entry and the second play is served the first's song for the whole
        TTL — which is now a day."""
        upper = _source_cache_key("https://www.youtube.com/watch?v=aBcDeF")
        lower = _source_cache_key("https://www.youtube.com/watch?v=AbCdEf")
        assert upper != lower
        assert upper.endswith("v=aBcDeF")

    def test_a_url_is_still_stripped(self) -> None:
        key = _source_cache_key("  https://yt.com/v=Ab  ")
        assert key == "ytdl:source:https://yt.com/v=Ab"

    def test_a_scheme_less_link_keeps_its_case(self) -> None:
        """What users paste. parse_url reads it as a link, so its key must too, or
        two ids differing only in case share an entry."""
        upper = _source_cache_key("youtu.be/aBcDeFgHiJk")
        assert upper == "ytdl:source:youtu.be/aBcDeFgHiJk"
        assert upper != _source_cache_key("youtu.be/AbCdEfGhIjK")

    def test_a_search_holding_a_link_is_still_a_search(self) -> None:
        """Words around a link are a search, which parse_input folds like any
        other."""
        key = _source_cache_key("ytsearch:https://youtu.be/aBcDeFgHiJk Live")
        assert key == "ytdl:source:ytsearch:https://youtu.be/abcdefghijk live"

    def test_a_link_shaped_search_still_folds(self) -> None:
        """A slash alone does not make a link, so this stays one entry."""
        assert _source_cache_key("AC/DC Back in Black") == _source_cache_key(
            "ac/dc back in black"
        )


class TestSourceCacheRevalidation:
    """A hit older than _YT_SOURCE_FRESH_SECS is served as-is and refreshed behind
    the reply, so a repeat play inside the day is one Redis GET."""

    @staticmethod
    def _entry(**over: Any) -> dict[str, Any]:
        return {
            "webpage_url": "https://www.youtube.com/watch?v=old",
            "title": "Stale Song",
            "duration": 120,
            "uploader": "Chan",
            "thumbnail": None,
        } | over

    @staticmethod
    async def _stored(redis: aioredis.Redis, key: str) -> Any:
        raw = await redis.get(key)
        assert raw is not None
        return json.loads(raw)

    async def _hit(
        self,
        ctx: MagicMock,
        redis: aioredis.Redis,
        query: str,
        *,
        flat: bool = False,
        expected_duration: Optional[int] = None,
    ) -> Any:
        return await YTDL.yt_source(
            ctx.author,
            query,
            redis=redis,
            query_source="search",
            **_ANALYTICS,
            user_input=None,
            flat=flat,
            expected_duration=expected_duration,
            source_id="",
            collection_id="",
        )

    @staticmethod
    def _ranked_video_first() -> dict[str, Any]:
        """What YouTube answers for a hit single: the music video on top, the album
        master below it."""
        return {
            "_type": "playlist",
            "entries": [
                {
                    "id": "musicvideo",
                    "title": "Shape of You [Official Video]",
                    "duration": 264,
                    "uploader": "Ed Sheeran",
                },
                {
                    "id": "master",
                    "title": "Shape of You",
                    "duration": 234,
                    "uploader": "Ed Sheeran",
                },
            ],
        }

    def test_an_entry_with_no_stamp_reads_as_fresh(self) -> None:
        """Written by a build that stamped nothing — and carrying that build's one-hour
        TTL, so it expires before staleness could matter. Read as stale, the first
        minutes after a deploy would revalidate the whole cache."""
        assert not _source_entry_is_stale(self._entry())
        assert not _source_entry_is_stale("not a dict")

    def test_a_fresh_stamp_reads_as_fresh_and_an_old_one_as_stale(self) -> None:
        assert not _source_entry_is_stale(self._entry(cached_at=time.time()))
        assert _source_entry_is_stale(
            self._entry(cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1)
        )

    async def test_a_stale_search_hit_serves_the_entry_and_refreshes_it(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        await fake_redis.set(
            "ytdl:source:stale search",
            wire.dumps(self._entry(cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1)),
        )
        flat = {
            "_type": "playlist",
            "entries": [
                {
                    "id": "new1",
                    "title": "Fresh Song",
                    "duration": 200,
                    "uploader": "Chan",
                }
            ],
        }
        with patch("src.youtube._ytdlp_extract", return_value=flat) as mock_extract:
            qobj = await self._hit(mock_ctx, fake_redis, "stale search")
            # The reply is served from the entry that was there, not the refresh.
            assert qobj.title == "Stale Song"
            assert mock_extract.call_count == 0
            await asyncio.gather(*tuple(youtube._SOURCE_REVALIDATIONS))

        rewritten = await self._stored(fake_redis, "ytdl:source:stale search")
        assert rewritten["title"] == "Fresh Song"
        assert rewritten["webpage_url"] == "https://www.youtube.com/watch?v=new1"
        assert rewritten["cached_at"] == pytest.approx(time.time(), abs=60)
        assert await fake_redis.ttl("ytdl:source:stale search") == _YT_SOURCE_TTL

    async def test_a_refresh_re_picks_by_length(
        self, fake_redis: aioredis.Redis
    ) -> None:
        """The refresh chooses under the rule its resolve used. YouTube ranks the
        music video first, so a term that matched the album master's length has to
        match it again or the refresh writes the wrong recording over it."""
        key = "ytdl:source:ytsearch3:shape of you"
        await fake_redis.set(
            key,
            wire.dumps(
                self._entry(
                    webpage_url="https://www.youtube.com/watch?v=master",
                    duration=234,
                    cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1,
                )
            ),
        )
        with patch(
            "src.youtube._ytdlp_extract", return_value=self._ranked_video_first()
        ):
            await youtube._revalidate_source(
                fake_redis, key, "ytsearch3:shape of you", expected_duration=233
            )

        rewritten = await self._stored(fake_redis, key)
        assert rewritten["webpage_url"] == "https://www.youtube.com/watch?v=master"
        assert rewritten["duration"] == 234

    async def test_a_stale_hit_hands_the_refresh_the_length_it_resolved_with(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The seam: a length only narrows the refresh if the hit passes its own one
        down. Without it the entry survives the hour and not the refresh behind it."""
        key = "ytdl:source:ytsearch3:shape of you"
        await fake_redis.set(
            key,
            wire.dumps(
                self._entry(
                    webpage_url="https://www.youtube.com/watch?v=master",
                    duration=234,
                    cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1,
                )
            ),
        )
        with patch(
            "src.youtube._ytdlp_extract", return_value=self._ranked_video_first()
        ):
            await self._hit(
                mock_ctx, fake_redis, "shape of you", flat=True, expected_duration=233
            )
            await asyncio.gather(*tuple(youtube._SOURCE_REVALIDATIONS))

        rewritten = await self._stored(fake_redis, key)
        assert rewritten["webpage_url"] == "https://www.youtube.com/watch?v=master"

    async def test_a_fresh_hit_refreshes_nothing(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        await fake_redis.set(
            "ytdl:source:fresh search",
            wire.dumps(self._entry(cached_at=time.time())),
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            await self._hit(mock_ctx, fake_redis, "fresh search")
        assert not youtube._SOURCE_REVALIDATIONS
        mock_extract.assert_not_called()

    async def test_a_stale_music_answer_refreshes_nothing(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """Music search answered because the search failed. A refresh re-runs that
        search, and for an age-restricted top hit it finds the very video that
        failed and would write it back over the answer."""
        await fake_redis.set(
            "ytdl:source:age gated",
            wire.dumps(
                self._entry(
                    cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1, via="music"
                )
            ),
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            qobj = await self._hit(mock_ctx, fake_redis, "age gated")
        assert qobj.title == "Stale Song"
        assert not youtube._SOURCE_REVALIDATIONS
        mock_extract.assert_not_called()

    @pytest.mark.parametrize(
        "link", ["https://www.youtube.com/watch?v=oldOne", "youtu.be/oldOne12345"]
    )
    async def test_a_stale_link_refreshes_nothing(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis, link: str
    ) -> None:
        """What ages is the ranking a SEARCH resolved through. A link's mapping is
        the link, and refreshing one would cost a full extraction to learn that."""
        await fake_redis.set(
            f"ytdl:source:{link}",
            wire.dumps(self._entry(cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1)),
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            await self._hit(mock_ctx, fake_redis, link)
        assert not youtube._SOURCE_REVALIDATIONS
        mock_extract.assert_not_called()

    async def test_a_refresh_that_resolves_nothing_leaves_the_entry_alone(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """A live result or one without a duration: the stale entry still plays, so
        it outlives the attempt rather than being dropped."""
        stale = self._entry(cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1)
        await fake_redis.set("ytdl:source:live search", wire.dumps(stale))
        live = {
            "_type": "playlist",
            "entries": [{"id": "l1", "title": "Live", "live_status": "is_live"}],
        }
        with patch("src.youtube._ytdlp_extract", return_value=live):
            await self._hit(mock_ctx, fake_redis, "live search")
            await asyncio.gather(*tuple(youtube._SOURCE_REVALIDATIONS))

        assert await self._stored(fake_redis, "ytdl:source:live search") == stale

    async def test_a_failed_refresh_does_not_escape_the_task(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The reply has already gone out from the entry this failed to refresh."""
        await fake_redis.set(
            "ytdl:source:boom search",
            wire.dumps(self._entry(cached_at=time.time() - _YT_SOURCE_FRESH_SECS - 1)),
        )
        with patch("src.youtube._ytdlp_extract", side_effect=RuntimeError("nope")):
            await self._hit(mock_ctx, fake_redis, "boom search")
            await asyncio.gather(*tuple(youtube._SOURCE_REVALIDATIONS))


class TestWarmWorker:
    """What prewarm() hands each worker. The pool owns lifecycle only, so the warm-up
    is supplied by this module, like every other callable it submits."""

    def test_builds_one_youtubedl_from_a_copy_of_the_stream_opts(self) -> None:
        """The first YoutubeDL a process builds discovers plugins and probes for a JS
        runtime — 166-339 ms every later construction skips. The copy is the rule
        _ytdlp_extract already follows: YoutubeDL writes into the params it is given,
        and the opts profiles are shared module state."""
        with patch("src.youtube.youtube_dl") as mock_ytdl:
            warm_worker()

        mock_ytdl.YoutubeDL.assert_called_once()
        (params,) = mock_ytdl.YoutubeDL.call_args.args
        assert params == _YTDL_STREAM_OPTS
        assert params is not _YTDL_STREAM_OPTS


class TestYtPlaylistEntries:
    """What a flat playlist entry puts on its queue card. The entries yt-dlp returns
    carry duration and uploader outright and a thumbnails collection _slim_info drops,
    so these run the real slimming rather than a hand-written entry."""

    @staticmethod
    def _raw_entry(video_id: str, **overrides: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": video_id,
            "title": f"Song {video_id}",
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "duration": 244,
            "uploader": "a-ha",
            "channel": "a-ha - Topic",
            "thumbnails": [
                {"url": "https://i.ytimg.com/vi/x/default.jpg"},
                {"url": "https://i.ytimg.com/vi/x/hq720.jpg"},
            ],
        }
        entry.update(overrides)
        return entry

    async def _playlist(
        self, mock_ctx: MagicMock, entries: list[Any]
    ) -> list[QueueObject]:
        async def _extract(_request: Any) -> Any:
            return _slim_info({"_type": "playlist", "entries": entries})

        with patch("src.youtube._run_extract", new=_extract):
            playlist = await YTDL.yt_playlist(
                "https://www.youtube.com/playlist?list=PL1",
                mock_ctx.author,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input="https://www.youtube.com/playlist?list=PL1",
                collection_id="",
            )
        return playlist.tracks

    async def test_a_short_gets_the_same_url_a_pasted_link_would(
        self, mock_ctx: MagicMock
    ) -> None:
        """_extract_video sets a Short's `url` to /shorts/{id}. Read from there, one
        video has two identities: a second ytdl:stream key, a -remove that misses it,
        and a play_history row the dedup index reads as a different song."""
        (qobj,) = await self._playlist(
            mock_ctx,
            [self._raw_entry("sh0rt", url="https://www.youtube.com/shorts/sh0rt")],
        )
        assert qobj.webpage_url == "https://www.youtube.com/watch?v=sh0rt"

    async def test_a_track_carries_duration_uploader_and_thumbnail(
        self, mock_ctx: MagicMock
    ) -> None:
        (qobj,) = await self._playlist(mock_ctx, [self._raw_entry("abc")])
        assert qobj.duration == 244
        assert qobj.uploader == "a-ha"
        assert qobj.thumbnail == "https://i.ytimg.com/vi/x/hq720.jpg"

    async def test_uploader_falls_back_to_channel(self, mock_ctx: MagicMock) -> None:
        """yt-dlp also parses lockupViewModel results, which carry fewer fields than
        the videoRenderer ones."""
        (qobj,) = await self._playlist(
            mock_ctx, [self._raw_entry("lockup", uploader=None)]
        )
        assert qobj.uploader == "a-ha - Topic"

    async def test_a_live_entry_still_queues_without_a_duration(
        self, mock_ctx: MagicMock
    ) -> None:
        """duration is None on a live entry. The card renders an unknown length; the
        playlist must not lose the track over it."""
        (qobj,) = await self._playlist(
            mock_ctx,
            [self._raw_entry("live", duration=None, live_status="is_live")],
        )
        assert qobj.duration is None
        assert qobj.title == "Song live"


class TestCacheWritability:
    def test_an_unwritable_cache_directory_is_named_at_startup(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A volume created root-owned stays root-owned for uid 10001: seen live,
        with yt-dlp's own PermissionError the only trace, once per store."""
        sigfuncs = tmp_path / "yt-dlp" / "youtube-sigfuncs"
        sigfuncs.mkdir(parents=True)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        monkeypatch.setattr(
            youtube.os, "access", lambda path, _mode: path != str(sigfuncs)
        )

        with caplog.at_level(logging.WARNING):
            youtube.warn_if_cache_unwritable()

        assert "not writable" in caplog.text
        assert "youtube-sigfuncs" in caplog.text

    def test_a_writable_or_absent_cache_says_nothing(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        with caplog.at_level(logging.WARNING):
            youtube.warn_if_cache_unwritable()
            (tmp_path / "yt-dlp").mkdir()
            youtube.warn_if_cache_unwritable()
        assert "not writable" not in caplog.text


class TestMixRepeats:
    """yt-dlp walks a Mix one window at a time and can yield a video it already
    yielded: one walk returned 1,671 entries for 492 videos. A Mix keeps each video
    once; a playlist keeps what its owner put there."""

    @staticmethod
    def _entries(*ids: str) -> list[dict[str, Any]]:
        return [
            {
                "id": video_id,
                "title": f"Song {video_id}",
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "duration": 100,
            }
            for video_id in ids
        ]

    @staticmethod
    def _urls(queued: list[QueueObject]) -> list[str]:
        return [q.webpage_url.rsplit("=", 1)[1] for q in queued]

    async def _fetch(
        self,
        ctx: MagicMock,
        list_id: str,
        ids: tuple[str, ...],
        redis: Optional[aioredis.Redis] = None,
    ) -> list[QueueObject]:
        url = f"https://www.youtube.com/watch?v={ids[0]}&list={list_id}"
        data = {"_type": "playlist", "id": list_id, "entries": self._entries(*ids)}
        with patch("src.youtube._ytdlp_extract", return_value=data):
            playlist = await YTDL.yt_playlist(
                url,
                ctx.author,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=url,
                redis=redis,
                collection_id="",
            )
        return playlist.tracks

    @pytest.mark.parametrize("list_id", ["RDa", "RDAMVMa"])
    async def test_a_mix_keeps_each_video_once_in_first_seen_order(
        self, mock_ctx: MagicMock, list_id: str
    ) -> None:
        """RDAMVM is the same Mix reached through YouTube Music."""
        queued = await self._fetch(mock_ctx, list_id, ("a", "b", "c", "a", "b", "d"))
        assert self._urls(queued) == ["a", "b", "c", "d"]
        # Positions come from the kept tracks, so a dropped repeat leaves no gap.
        assert [q.queue_position for q in queued] == [0, 1, 2, 3]

    @pytest.mark.parametrize("list_id", ["PLmine", "RDCLAK5uy_kmPRjHDECIcuVwnKsx2Ng"])
    async def test_a_playlist_keeps_a_video_its_owner_added_twice(
        self, mock_ctx: MagicMock, list_id: str
    ) -> None:
        """A curated RDCLAK5uy_ list shares the Mix prefix and is a playlist: the tab
        extractor walks it with a header count and never repeats itself."""
        queued = await self._fetch(mock_ctx, list_id, ("a", "b", "a"))
        assert self._urls(queued) == ["a", "b", "a"]

    async def test_the_cache_holds_the_mix_without_its_repeats(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """Deduplicated before the write, so a paste inside the window does not
        bring the repeats back."""
        await self._fetch(mock_ctx, "RDa", ("a", "b", "a"), fake_redis)
        with patch("src.youtube._ytdlp_extract") as extract:
            url = "https://www.youtube.com/watch?v=a&list=RDa"
            again = await YTDL.yt_playlist(
                url,
                mock_ctx.author,
                query_source="youtube.com",
                **_ANALYTICS,
                user_input=url,
                redis=fake_redis,
                collection_id="",
            )
        extract.assert_not_called()
        assert self._urls(again.tracks) == ["a", "b"]

    def test_the_repeat_count_rides_the_span(self) -> None:
        """The walk's own size and what was queued disagree for a repeating Mix,
        and the trace is where that has to be visible. A real span, never a patched
        get_current_span: that function is OpenTelemetry's global, and the log line
        beside the attribute reads it too."""
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")
        url = "https://www.youtube.com/watch?v=a&list=RDa"
        with tracer.start_as_current_span("unique"):
            _playlist_tracks(
                cast(Any, {"id": "RDa", "entries": self._entries("a", "b")}), url
            )
        with tracer.start_as_current_span("repeats"):
            tracks, unavailable = _playlist_tracks(
                cast(Any, {"id": "RDa", "entries": self._entries("a", "a", "b", "a")}),
                url,
            )
        with tracer.start_as_current_span("kept"):
            kept, kept_unavailable = _playlist_tracks(
                cast(Any, {"id": "PLx", "entries": self._entries("a", "a")}), url
            )
        unique, repeats, owned = exporter.get_finished_spans()
        assert len(tracks) == 2
        # A dropped repeat is not an unavailable video.
        assert unavailable == 0
        assert "ytdl.playlist_repeats" not in (unique.attributes or {})
        assert (repeats.attributes or {})["ytdl.playlist_repeats"] == 2
        assert (repeats.attributes or {})["ytdl.playlist_repeats_dropped"] is True
        # A playlist's repeats are counted and kept.
        assert len(kept) == 2
        assert kept_unavailable == 0
        assert (owned.attributes or {})["ytdl.playlist_repeats"] == 1
        assert (owned.attributes or {})["ytdl.playlist_repeats_dropped"] is False


class TestUnavailableEntries:
    """A private or deleted video in a flat playlist arrives as its id alone — no
    title, no duration — and would otherwise queue under its id and fail at its
    turn. It is dropped and counted, so the confirmation can say how many went."""

    _URL = "https://www.youtube.com/playlist?list=PLx"

    @staticmethod
    def _entry(video_id: str, **overrides: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": video_id,
            "title": f"Song {video_id}",
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "duration": 100,
        }
        entry.update(overrides)
        return entry

    def _tracks(self, *entries: Any, list_id: str = "PLx") -> tuple[list[str], int]:
        tracks, unavailable = _playlist_tracks(
            cast(Any, {"id": list_id, "entries": list(entries)}), self._URL
        )
        return [t.webpage_url.rsplit("=", 1)[1] for t in tracks], unavailable

    def test_an_id_only_entry_is_dropped_and_counted(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            ids, unavailable = self._tracks(
                self._entry("a"),
                {"id": "jYC5BcL7YtQ", "title": None, "duration": None},
                self._entry("b"),
            )
        assert ids == ["a", "b"]
        assert unavailable == 1
        assert "jYC5BcL7YtQ" in caplog.text

    def test_a_null_and_an_id_less_entry_are_counted(self) -> None:
        ids, unavailable = self._tracks(
            None, self._entry("a"), {"title": "no id", "duration": 100}
        )
        assert ids == ["a"]
        assert unavailable == 2

    def test_a_live_entry_is_kept(self) -> None:
        """A title and no duration: live, not unavailable."""
        ids, unavailable = self._tracks(
            self._entry("live", duration=None, live_status="is_live")
        )
        assert ids == ["live"]
        assert unavailable == 0

    def test_an_entry_with_a_duration_and_no_title_is_named_by_its_id(self) -> None:
        tracks, unavailable = _playlist_tracks(
            cast(Any, {"id": "PLx", "entries": [self._entry("untitled", title=None)]}),
            self._URL,
        )
        assert [(t.title, t.duration) for t in tracks] == [("untitled", 100)]
        assert unavailable == 0

    def test_a_mix_counts_an_unavailable_video_it_repeats_once(self) -> None:
        """The repeat is the walk's, not a second unavailable video."""
        gone = {"id": "gone"}
        ids, unavailable = self._tracks(
            self._entry("a"), gone, self._entry("a"), gone, list_id="RDa"
        )
        assert ids == ["a"]
        assert unavailable == 1

    def test_the_unavailable_count_rides_the_span(self) -> None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("test")
        with tracer.start_as_current_span("clean"):
            self._tracks(self._entry("a"))
        with tracer.start_as_current_span("dropped"):
            self._tracks(None, {"id": "gone"}, self._entry("a"))
        clean, dropped = exporter.get_finished_spans()
        assert "ytdl.playlist_unavailable" not in (clean.attributes or {})
        assert (dropped.attributes or {})["ytdl.playlist_unavailable"] == 2


class TestPlaylistCache:
    """The most expensive resolve in the system, cached and single-flighted. The
    entry list is stored; the requester, analytics and user_input are per request."""

    @staticmethod
    def _entries(*ids: str) -> list[dict[str, Any]]:
        return [
            {
                "id": video_id,
                "title": f"Song {video_id}",
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "duration": 100,
                "uploader": "Chan",
            }
            for video_id in ids
        ]

    async def _resolve(
        self,
        ctx: MagicMock,
        redis: aioredis.Redis,
        url: str,
        *,
        ask: Ask = _ANALYTICS,
    ) -> YoutubePlaylist:
        return await YTDL.yt_playlist(
            url,
            ctx.author,
            query_source="youtube.com",
            **ask,
            user_input=url,
            redis=redis,
            collection_id="",
        )

    async def _fetch(
        self,
        ctx: MagicMock,
        redis: aioredis.Redis,
        url: str,
        *,
        ask: Ask = _ANALYTICS,
    ) -> list[QueueObject]:
        return (await self._resolve(ctx, redis, url, ask=ask)).tracks

    async def test_a_second_paste_inside_the_window_is_one_redis_get(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        url = "https://www.youtube.com/playlist?list=PLcache"
        data = {"_type": "playlist", "entries": self._entries("a1", "a2")}
        with patch("src.youtube._ytdlp_extract", return_value=data) as mock_extract:
            first = await self._fetch(mock_ctx, fake_redis, url)
            second = await self._fetch(mock_ctx, fake_redis, url)

        assert mock_extract.call_count == 1
        assert [q.webpage_url for q in first] == [q.webpage_url for q in second]
        assert [q.title for q in second] == ["Song a1", "Song a2"]
        assert await fake_redis.ttl("ytdl:playlist:v3:PLcache") == _YT_PLAYLIST_TTL

    async def test_every_entry_point_to_one_collection_shares_the_entry(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """Keyed on the pasted URL, a watch link copied mid-playlist and the
        playlist page itself fragment the cache into an entry each."""
        data = {"_type": "playlist", "entries": self._entries("b1")}
        with patch("src.youtube._ytdlp_extract", return_value=data) as mock_extract:
            await self._fetch(
                mock_ctx, fake_redis, "https://www.youtube.com/playlist?list=PLsame"
            )
            await self._fetch(
                mock_ctx,
                fake_redis,
                "https://www.youtube.com/watch?v=b1&list=PLsame&index=4",
            )
            await self._fetch(
                mock_ctx, fake_redis, "https://www.youtube.com/playlist?list=PLsame&t=9"
            )

        assert mock_extract.call_count == 1
        assert await fake_redis.keys("ytdl:playlist:*") == [b"ytdl:playlist:v3:PLsame"]

    def test_a_url_with_no_list_id_keys_on_itself(self) -> None:
        assert youtube._playlist_cache_key("https://sc.com/set/x") == (
            "ytdl:playlist:v3:https://sc.com/set/x"
        )

    async def test_two_users_pasting_one_collection_run_one_extraction(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        url = "https://www.youtube.com/playlist?list=PLrace"
        release = asyncio.Event()
        calls = 0

        async def _slow_extract(_request: Any) -> Any:
            nonlocal calls
            calls += 1
            await release.wait()
            return {"_type": "playlist", "entries": self._entries("c1")}

        with patch("src.youtube._run_extract", new=_slow_extract):
            both = asyncio.gather(
                self._fetch(mock_ctx, fake_redis, url),
                self._fetch(mock_ctx, fake_redis, url),
            )
            for _ in range(3):
                await asyncio.sleep(0)
            release.set()
            first, second = await both

        assert calls == 1
        assert len(first) == len(second) == 1

    async def test_the_cache_cannot_resurrect_a_skipped_entry(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """A null entry, an id-less one, and a private video's id-only one are all
        dropped before the write, so the hit sees what the miss did — and reports
        the same count of them."""
        url = "https://www.youtube.com/playlist?list=PLskip"
        entries: list[Any] = [
            None,
            *self._entries("d1"),
            {"title": "no id here"},
            {"id": "private"},
            *self._entries("d2"),
        ]
        data = {"_type": "playlist", "entries": entries}
        with patch("src.youtube._ytdlp_extract", return_value=data) as mock_extract:
            miss = await self._resolve(mock_ctx, fake_redis, url)
            hit = await self._resolve(mock_ctx, fake_redis, url)

        assert mock_extract.call_count == 1
        assert [q.webpage_url for q in miss.tracks] == [
            q.webpage_url for q in hit.tracks
        ]
        assert len(hit.tracks) == 2
        assert miss.unavailable == hit.unavailable == 3
        # Positions count kept tracks, so the drops leave no gaps.
        assert [q.queue_position for q in hit.tracks] == [0, 1]

    async def test_a_hit_returns_the_title_the_miss_extracted(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """Read from the top-level info-dict through _slim_info, which slims the
        worker's result and must leave the playlist's title on it."""
        url = "https://www.youtube.com/playlist?list=PLEFC01F5D8255CE9B"
        title = "David Bowie: From The Beginning"
        data = _slim_info(
            {"_type": "playlist", "title": title, "entries": self._entries("f1")}
        )
        with patch("src.youtube._ytdlp_extract", return_value=data) as mock_extract:
            miss = await self._resolve(mock_ctx, fake_redis, url)
            hit = await self._resolve(mock_ctx, fake_redis, url)

        assert mock_extract.call_count == 1
        assert miss.title == hit.title == title
        assert (miss.unavailable, hit.unavailable) == (0, 0)
        stored = json.loads(
            cast(bytes, await fake_redis.get("ytdl:playlist:v3:PLEFC01F5D8255CE9B"))
        )
        assert stored["title"] == title
        assert stored["unavailable"] == 0
        assert [e["webpage_url"] for e in stored["entries"]] == [
            "https://www.youtube.com/watch?v=f1"
        ]

    @pytest.mark.parametrize("extracted", [{}, {"title": ""}], ids=["absent", "empty"])
    async def test_an_untitled_playlist_has_no_title(
        self,
        mock_ctx: MagicMock,
        fake_redis: aioredis.Redis,
        extracted: dict[str, Any],
    ) -> None:
        url = "https://www.youtube.com/playlist?list=PLnotitle"
        data = {"_type": "playlist", **extracted, "entries": self._entries("g1")}
        with patch("src.youtube._ytdlp_extract", return_value=data):
            miss = await self._resolve(mock_ctx, fake_redis, url)
            hit = await self._resolve(mock_ctx, fake_redis, url)

        assert miss.title is hit.title is None

    async def test_a_hit_missing_the_playlist_fields_still_parses(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        url = "https://www.youtube.com/playlist?list=PLbare"
        entry = {"webpage_url": "https://www.youtube.com/watch?v=h1", "title": "H1"}
        await fake_redis.set(
            "ytdl:playlist:v3:PLbare", wire.dumps({"entries": [entry]})
        )
        with patch("src.youtube._ytdlp_extract") as mock_extract:
            hit = await self._resolve(mock_ctx, fake_redis, url)

        mock_extract.assert_not_called()
        assert (hit.title, hit.unavailable) == (None, 0)
        assert [q.title for q in hit.tracks] == ["H1"]

    async def test_an_empty_playlist_is_not_cached(
        self, mock_ctx: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """A private or unavailable playlist extracts to no entries too, and a
        quarter hour is a long time to answer a retry with the same nothing."""
        url = "https://www.youtube.com/playlist?list=PLempty"
        with patch(
            "src.youtube._ytdlp_extract", return_value={"_type": "playlist"}
        ) as mock_extract:
            assert await self._fetch(mock_ctx, fake_redis, url) == []
            assert await self._fetch(mock_ctx, fake_redis, url) == []

        assert mock_extract.call_count == 2
        assert await fake_redis.keys("ytdl:playlist:*") == []

    async def test_a_hit_carries_this_request_s_requester_and_positions(
        self, mock_ctx: MagicMock, mock_author: MagicMock, fake_redis: aioredis.Redis
    ) -> None:
        """The entries are shared; who asked and where the tracks land are not."""
        url = "https://www.youtube.com/playlist?list=PLwho"
        data = {"_type": "playlist", "entries": self._entries("e1", "e2")}
        with patch("src.youtube._ytdlp_extract", return_value=data):
            await self._fetch(mock_ctx, fake_redis, url)
            second = await YTDL.yt_playlist(
                url,
                mock_author,
                query_source="youtube.com",
                queued_at=_ANALYTICS["queued_at"],
                queue_position=7,
                user_input="the second paste",
                redis=fake_redis,
                collection_id="",
            )

        assert [q.requester for q in second.tracks] == [mock_author, mock_author]
        assert [q.queue_position for q in second.tracks] == [7, 8]
        assert {q.user_input for q in second.tracks} == {"the second paste"}


class TestSlimInfoReturnContract:
    """The success-path return value crosses the process boundary on *every* extraction.

    TestProcessBoundaryContract covers the arguments and the callable; this covers the
    info-dict _ytdlp_extract returns, which the rest of the suite never exercises
    against a realistic shape. _slim_info is what makes it picklable at all."""

    def test_a_realistic_raw_info_dict_is_genuinely_unpicklable(self) -> None:
        """Guards the premise: if this ever starts pickling on its own, the fix below is
        no longer needed and this test should be revisited, not deleted silently.
        """
        with pytest.raises((TypeError, pickle.PicklingError)):
            pickle.dumps(_realistic_raw_info())

    def test_slimmed_info_round_trips_through_pickle(self) -> None:
        """_ytdlp_extract's return value survives the boundary. The
        pool pickles results synchronously, so a value that fails here fails *every*
        extraction with an opaque pickling error."""
        # cast to a plain dict: these assertions poke raw content, not the narrowed
        # YTDLExtractResult contract, and a realistic raw dict is never slimmed to None.
        slim = cast(dict[str, Any], _slim_info(_realistic_raw_info()))
        restored = pickle.loads(pickle.dumps(slim))
        assert restored["url"] == slim["url"]
        assert restored["webpage_url"] == slim["webpage_url"]

    async def test_the_cache_entry_records_the_extraction_that_wrote_it(
        self, fake_redis: aioredis.Redis
    ) -> None:
        """Whatever span reaches _cache_stream IS the extraction that minted the URL,
        so the entry carries its traceparent — the enqueue-time warm, the one-ahead
        prefetch, or an in-band resolve. That stamp is the only record of where a URL
        came from once it is serving from cache."""
        from src.util import traceparent_context

        expire = int(time.time()) + 3600
        data = cast(
            Any,
            {"url": f"https://cdn/v?expire={expire}", "webpage_url": "https://yt/v=1"},
        )
        span = trace_api.NonRecordingSpan(
            trace_api.SpanContext(
                trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
                span_id=0x00F067AA0BA902B7,
                is_remote=False,
                trace_flags=trace_api.TraceFlags(trace_api.TraceFlags.SAMPLED),
            )
        )
        with trace_api.use_span(span, end_on_exit=False):
            assert await _cache_stream(fake_redis, "ytdl:stream:x", data)

        cached = json.loads(cast(Any, await fake_redis.get("ytdl:stream:x")))
        ctx = traceparent_context(cached["traceparent"])
        assert ctx is not None
        assert ctx.trace_id == 0x4BF92F3577B34DA6A3CE929D0E0E4736

    async def test_an_untraced_write_leaves_the_entry_unstamped(
        self, fake_redis: aioredis.Redis
    ) -> None:
        """A cache write outside any span — and every entry written before this
        field existed. The reader treats an absent key as "nothing to link"."""
        expire = int(time.time()) + 3600
        data = cast(
            Any,
            {"url": f"https://cdn/v?expire={expire}", "webpage_url": "https://yt/v=2"},
        )
        assert await _cache_stream(fake_redis, "ytdl:stream:y", data)
        cached = json.loads(cast(Any, await fake_redis.get("ytdl:stream:y")))
        assert "traceparent" not in cached

    def test_slimmed_info_keeps_every_field_callers_read(self) -> None:
        """No consumed field is lost to slimming. _STREAM_CACHE_FIELDS is the exhaustive
        set of info-dict keys this codebase reads; each one present in the raw dict must
        survive, unchanged."""
        raw = _realistic_raw_info()
        slim = cast(dict[str, Any], _slim_info(raw))
        for field in _STREAM_CACHE_FIELDS:
            if field in raw:
                assert slim.get(field) == raw[field], f"{field} lost or altered"

    def test_slimmed_info_drops_the_oversized_collections(self) -> None:
        """The performance half: the large lists no caller reads are gone, so they are
        not serialised worker->parent on every extraction."""
        slim = cast(dict[str, Any], _slim_info(_realistic_raw_info()))
        for field in _UNUSED_INFO_COLLECTIONS:
            assert field not in slim, f"{field} should have been dropped"

    def test_slimming_preserves_search_entries_but_slims_each(self) -> None:
        """A search/playlist wrapper's `entries` list must survive (yt_source unwraps it),
        but each entry carries its own formats ladder that must be dropped too."""
        wrapper = {
            "_type": "playlist",
            "entries": [_realistic_raw_info(), None, _realistic_raw_info()],
        }
        slim = cast(dict[str, Any], _slim_info(wrapper))
        entries = slim["entries"]
        assert len(entries) == 3
        assert entries[1] is None  # null entries (deleted/private) are preserved
        for entry in (entries[0], entries[2]):
            assert entry["webpage_url"] == "https://www.youtube.com/watch?v=test"
            for field in _UNUSED_INFO_COLLECTIONS:
                assert field not in entry
        pickle.loads(pickle.dumps(slim))  # the whole wrapper still round-trips

    def test_slimming_keeps_the_largest_thumbnail_url(self) -> None:
        """thumbnails[] leaves with the other oversized collections, but the one URL
        callers render must not go with it. yt-dlp orders that list ascending by size,
        so the last entry is the one to keep."""
        slim = cast(dict[str, Any], _slim_info(_realistic_raw_info(thumbnail=None)))
        assert slim["thumbnail"] == "https://img/2.jpg"
        assert "thumbnails" not in slim

    def test_a_thumbnail_the_extractor_set_itself_wins(self) -> None:
        """A processed info-dict already names one; the collection is the fallback."""
        slim = cast(dict[str, Any], _slim_info(_realistic_raw_info()))
        assert slim["thumbnail"] == "https://img.yt.com/test.jpg"

    def test_no_thumbnails_collection_leaves_the_thumbnail_unset(self) -> None:
        """Unset stays unset — an invented value would be cached and rendered as a
        real one."""
        raw = _realistic_raw_info(thumbnail=None)
        del raw["thumbnails"]
        slim = cast(dict[str, Any], _slim_info(raw))
        assert slim["thumbnail"] is None

    def test_a_thumbnails_entry_without_a_url_is_ignored(self) -> None:
        """The last element is not guaranteed to be a usable dict. Reading `url` off
        one that has none raises inside the worker, which fails the whole extraction
        rather than losing one field."""
        slim = cast(
            dict[str, Any],
            _slim_info(
                _realistic_raw_info(thumbnail=None, thumbnails=[{"height": 720}])
            ),
        )
        assert slim["thumbnail"] is None

    def test_an_empty_thumbnails_collection_is_survivable(self) -> None:
        """yt-dlp emits `thumbnails: []` for a video that has none. Reading the last
        element of it would raise inside the worker, which fails the whole extraction
        rather than one field."""
        slim = cast(
            dict[str, Any],
            _slim_info(_realistic_raw_info(thumbnail=None, thumbnails=[])),
        )
        assert slim["thumbnail"] is None

    def test_each_entry_keeps_its_own_largest_thumbnail(self) -> None:
        """Playlist and search entries carry their own collection, dropped per entry —
        so the lift has to run at both levels, not just the top."""
        wrapper = {
            "_type": "playlist",
            "entries": [_realistic_raw_info(thumbnail=None), None],
        }
        slim = cast(dict[str, Any], _slim_info(wrapper))
        assert slim["entries"][0]["thumbnail"] == "https://img/2.jpg"
        assert "thumbnails" not in slim["entries"][0]

    def test_slimming_mines_the_audio_ladder_before_dropping_formats(self) -> None:
        """The ONE integration point of the whole retry ladder.

        `formats` is dropped in the same pass, so if the ladder is not attached here
        it exists nowhere afterwards and every fallback URL is gone for good. Nothing
        else in the suite covers it — the mining tests hand-build `audio_candidates`
        into a fixture, and every extraction test patches out _slim_info's caller — so
        without this the entire feature can be deleted with the suite still green.
        """
        raw = _realistic_raw_info(
            formats=_audio_ladder(), format_id="251", language="en"
        )
        slim = cast(dict[str, Any], _slim_info(raw))
        assert [c["format_id"] for c in slim["audio_candidates"]] == ["140", "249"]
        assert slim["format_id"] == "251"  # rung 0, carried at the top level
        assert "formats" not in slim
        # Cheap enough to ship, and picklable — it crosses the boundary every time.
        pickle.loads(pickle.dumps(slim))

    def test_each_search_entry_is_mined_too(self) -> None:
        """yt_source narrows to an entry, so an unmined one reaches playback with no
        ladder and silently falls back to single-URL behaviour."""
        wrapper = {
            "_type": "playlist",
            "entries": [
                _realistic_raw_info(
                    formats=_audio_ladder(), format_id="251", language="en"
                )
            ],
        }
        slim = cast(dict[str, Any], _slim_info(wrapper))
        entry = slim["entries"][0]
        assert [c["format_id"] for c in entry["audio_candidates"]] == ["140", "249"]
        assert "formats" not in entry

    def test_an_entry_with_no_formats_gets_no_ladder_key(self) -> None:
        """extract_flat playlist entries carry no `formats`, and must not gain an
        empty key — _candidate_ladder's legacy path is what serves them."""
        slim = cast(dict[str, Any], _slim_info({"url": "https://x", "title": "t"}))
        assert "audio_candidates" not in slim

    def test_slim_info_passes_none_through(self) -> None:
        """A failed extract_info returns None; callers branch on `data is None`, so
        slimming must not turn it into anything else."""
        assert _slim_info(None) is None


class TestExtractionErrorClassification:
    """_ytdlp_extract's worker-side rewrap of yt-dlp's own (unpicklable) errors.

    DownloadError's exc_info holds a live traceback, so it cannot cross the boundary
    and the parent would get an opaque pickling error instead of the reason. The
    worker re-raises a flat ExtractionError while the structure still exists; the far
    half is TestErrorAcrossBoundary in tests/test_ytdlp_pool.py."""

    def _real_downloaderror(self) -> Any:
        """A DownloadError shaped exactly like yt-dlp's: exc_info holds the ExtractorError
        that carries .expected / .video_id. Built without any network."""
        import sys

        from yt_dlp.utils import DownloadError, ExtractorError

        try:
            raise ExtractorError("Video unavailable", video_id="vid42", expected=True)
        except ExtractorError:
            return DownloadError(
                "ERROR: [youtube] vid42: Video unavailable",
                sys.exc_info(),  # type: ignore[arg-type]
            )

    def test_downloaderror_is_reclassified_with_its_fields_mined(self) -> None:
        from src.youtube import _ytdlp_extract

        real_error = self._real_downloaderror()
        fake_ydl = MagicMock()
        fake_ydl.extract_info.side_effect = real_error

        with patch("src.youtube.youtube_dl.YoutubeDL", return_value=fake_ydl):
            with pytest.raises(youtube.ExtractionError) as caught:
                _ytdlp_extract(ExtractRequest(url="http://x", opts=_YTDL_STREAM_OPTS))

        err = caught.value
        assert err.original_type == "DownloadError"
        assert err.video_id == "vid42"
        assert err.expected is True
        assert "Video unavailable" in err.message
        # `raise ... from e` — the original error is preserved as the cause, so the
        # worker traceback reaches the parent (as _RemoteTraceback across a real boundary).
        assert err.__cause__ is real_error

    def test_non_ytdlp_errors_are_not_swallowed(self) -> None:
        """Only yt-dlp's own errors get rewrapped. A programming error (KeyError, …) must
        propagate unchanged so it is not silently relabelled as an extraction failure.
        """
        from src.youtube import ExtractionError, _ytdlp_extract

        fake_ydl = MagicMock()
        fake_ydl.extract_info.side_effect = KeyError("bug")

        with patch("src.youtube.youtube_dl.YoutubeDL", return_value=fake_ydl):
            with pytest.raises(KeyError):
                _ytdlp_extract(ExtractRequest(url="http://x", opts=_YTDL_STREAM_OPTS))
        assert not isinstance(KeyError("bug"), ExtractionError)

    def test_extractionerror_survives_pickle_round_trip(self) -> None:
        """loads(dumps(...)), not dumps alone: a multi-arg __init__ without __reduce__
        serialises fine and fails only on the *parent* side while unpickling, which is
        exactly how the naive fix bricks the pool. Values, not just keys."""
        from src.youtube import ExtractionError

        err = ExtractionError(
            "ERROR: [youtube] v9: Video unavailable",
            original_type="DownloadError",
            expected=True,
            video_id="v9",
            cause_type="NameResolutionError",
            unsupported=True,
            blocked_host=True,
        )
        back = pickle.loads(pickle.dumps(err))

        assert isinstance(back, ExtractionError)
        assert str(back) == "ERROR: [youtube] v9: Video unavailable"
        assert back.message == err.message
        assert back.original_type == "DownloadError"
        assert back.expected is True
        assert back.video_id == "v9"
        assert back.cause_type == "NameResolutionError"
        assert back.unsupported is True
        assert back.blocked_host is True

    def test_unsupported_url_is_classified_from_the_wrapped_cause(self) -> None:
        """yt-dlp raises UnsupportedError, then extract_info re-raises a DownloadError
        carrying it in exc_info. The worker classifies .unsupported off that wrapped
        inner error so the flag survives the (otherwise unpicklable) boundary."""
        import sys

        from src.youtube import _ytdlp_extract

        try:
            raise UnsupportedError("https://example.com/not-media")
        except UnsupportedError:
            wrapped = DownloadError("ERROR: Unsupported URL", sys.exc_info())  # type: ignore[arg-type]

        fake_ydl = MagicMock()
        fake_ydl.extract_info.side_effect = wrapped
        with patch("src.youtube.youtube_dl.YoutubeDL", return_value=fake_ydl):
            with pytest.raises(youtube.ExtractionError) as caught:
                _ytdlp_extract(ExtractRequest(url="http://x", opts=_YTDL_STREAM_OPTS))
        assert caught.value.unsupported is True

    def test_non_unsupported_error_is_not_flagged_unsupported(self) -> None:
        """A garden-variety DownloadError (network failure, video unavailable) must
        classify with unsupported=False — only genuine UnsupportedError sets it."""
        from src.youtube import _ytdlp_extract

        fake_ydl = MagicMock()
        fake_ydl.extract_info.side_effect = self._real_downloaderror()
        with patch("src.youtube.youtube_dl.YoutubeDL", return_value=fake_ydl):
            with pytest.raises(youtube.ExtractionError) as caught:
                _ytdlp_extract(ExtractRequest(url="http://x", opts=_YTDL_STREAM_OPTS))
        assert caught.value.unsupported is False

    def test_user_message_shows_the_reason_for_an_expected_error(self) -> None:
        """expected=True is yt-dlp's own user-facing reason; show it minus the prefix."""
        from src.youtube import ExtractionError

        err = ExtractionError(
            "ERROR: [youtube] v9: Video unavailable",
            original_type="DownloadError",
            expected=True,
        )
        assert err.user_message == "[youtube] v9: Video unavailable"

    def test_user_message_is_generic_for_an_unexpected_error(self) -> None:
        """expected=False can carry yt-dlp's 'please report this issue on github.com/yt-dlp'
        boilerplate — never surface the raw text; full detail stays in the span/logs."""
        from src.youtube import ExtractionError

        err = ExtractionError(
            "ERROR: [generic] x: Unable to download webpage; please report this issue on "
            "https://github.com/yt-dlp/yt-dlp/issues",
            original_type="DownloadError",
            expected=False,
        )
        assert err.user_message == (
            "Couldn't load this track — the extractor hit an unexpected error."
        )
        assert "github.com" not in err.user_message

    def test_user_message_falls_back_when_expected_but_empty(self) -> None:
        from src.youtube import ExtractionError

        assert (
            ExtractionError("", expected=True).user_message
            == "Couldn't load this track."
        )


class TestExtractRequest:
    """The request object that crosses the process boundary. Its whole purpose is
    that `download` and `process` — two interchangeable bools — cannot be
    transposed; kw_only provides that, frozen and slots are for the crossing. Each
    is asserted separately: a `@dataclass(frozen=True)` dropping kw_only would look
    correct in review while silently restoring the original defect."""

    def test_flags_cannot_be_passed_positionally(self) -> None:
        """The defect this type exists to prevent: without kw_only,
        `ExtractRequest("u", opts, True, False)` is accepted and means
        download=True, process=False — the exact silent swap."""
        with pytest.raises(TypeError):
            ExtractRequest("http://x", {}, True, False)  # pyright: ignore[reportCallIssue]

    def test_is_frozen(self) -> None:
        """A worker must not mutate a request in a way the parent never sees."""
        req = ExtractRequest(url="http://x", opts={})
        with pytest.raises(FrozenInstanceError):
            req.download = True  # pyright: ignore[reportAttributeAccessIssue]

    def test_defaults_are_download_false_process_true(self) -> None:
        req = ExtractRequest(url="http://x", opts={})
        assert req.download is False
        assert req.process is True

    def test_survives_a_pickle_round_trip(self) -> None:
        """It is submitted to a ProcessPoolExecutor, so it must pickle: an
        unpicklable field added later breaks every extraction at once, and can brick
        the pool permanently. Asserted field-by-field rather than with `==` because a
        real opts profile carries a live `_YtdlpLogger`, which has no __eq__ and so
        compares by identity — equality would fail for an unrelated reason."""
        req = ExtractRequest(
            url="http://x", opts=dict(_YTDL_STREAM_OPTS), download=True
        )

        back = pickle.loads(pickle.dumps(req))

        assert (back.url, back.download, back.process) == (
            req.url,
            req.download,
            req.process,
        )
        assert sorted(back.opts) == sorted(req.opts)

    def test_pickles_with_a_plain_opts_dict(self) -> None:
        """With no live objects in opts the round-trip is fully equal — this is
        the assertion the test above would make if opts were plain data."""
        req = ExtractRequest(url="http://x", opts={"quiet": True}, process=False)
        assert pickle.loads(pickle.dumps(req)) == req

    def test_replace_derives_a_variant(self) -> None:
        """dataclasses.replace is how a caller varies one option without
        respelling the rest — the ergonomic that keeps growth cheap."""
        base = ExtractRequest(url="http://x", opts={})
        assert replace(base, download=True) == ExtractRequest(
            url="http://x", opts={}, download=True
        )
        assert base.download is False  # original untouched


class TestRunExtract:
    """`_run_extract` — the single call site for _ytdlp_extract, through which every
    extraction path routes. It forwards one opaque request, so these assert the
    plumbing (request reaches the worker unchanged, both seams stay patchable)
    rather than argument order, which the type system enforces."""

    async def test_forwards_the_request_unchanged(self) -> None:
        req = ExtractRequest(url="https://yt.com/v=x", opts={"quiet": True})
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(return_value={"title": "T"})
            await _run_extract(req)

        fn, forwarded = mock_pool.run.call_args[0]
        assert forwarded is req  # not rebuilt, not copied, not spread

    async def test_submits_the_module_level_ytdlp_extract(self) -> None:
        """The callable must be resolved per call, not captured at def time: ~29
        tests and tests/conftest.py patch `src.youtube._ytdlp_extract` and
        `src.youtube.ytdlp_pool`, and capturing either at import would make every
        one of those patches silently ineffective."""
        sentinel = MagicMock(name="patched_extract")
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(return_value=None)
            with patch("src.youtube._ytdlp_extract", sentinel):
                await _run_extract(ExtractRequest(url="https://yt.com/v=x", opts={}))

        assert mock_pool.run.call_args[0][0] is sentinel

    async def test_uses_the_pool_bound_at_call_time(self) -> None:
        """Same seam for the pool itself — conftest swaps in a thread pool."""
        req = ExtractRequest(url="https://yt.com/v=x", opts={})
        with patch("src.youtube.ytdlp_pool") as first:
            first.run = AsyncMock(return_value=None)
            await _run_extract(req)
        with patch("src.youtube.ytdlp_pool") as second:
            second.run = AsyncMock(return_value=None)
            await _run_extract(req)

        first.run.assert_awaited_once()
        second.run.assert_awaited_once()

    @pytest.mark.parametrize("download", [True, False])
    @pytest.mark.parametrize("process", [True, False])
    async def test_both_flags_reach_the_worker_independently(
        self, download: bool, process: bool
    ) -> None:
        """All four combinations still asserted: the type system stops a swap at
        construction, but nothing stops _run_extract from dropping or defaulting
        a field on the way to the pool."""
        req = ExtractRequest(
            url="https://yt.com/v=x", opts={}, download=download, process=process
        )
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(return_value=None)
            await _run_extract(req)

        forwarded = mock_pool.run.call_args[0][1]
        assert forwarded.download is download
        assert forwarded.process is process

    async def test_returns_the_pool_result_unchanged(self) -> None:
        """No post-processing here — _slim_info already ran in the worker."""
        payload = {"webpage_url": "https://yt.com/v=x", "title": "Song"}
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(return_value=payload)
            result = await _run_extract(
                ExtractRequest(url="https://yt.com/v=x", opts={})
            )
        assert result is payload

    async def test_none_result_is_passed_through(self) -> None:
        """A None extraction is a normal "nothing found" outcome, not an error."""
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(return_value=None)
            assert (
                await _run_extract(ExtractRequest(url="https://yt.com/v=x", opts={}))
                is None
            )

    async def test_pool_exception_propagates(self) -> None:
        """_classify_ytdlp_error already ran in the worker; _run_extract must not
        add a second layer of swallowing that would hide it from callers."""
        with patch("src.youtube.ytdlp_pool") as mock_pool:
            mock_pool.run = AsyncMock(side_effect=DownloadError("boom"))
            with pytest.raises(DownloadError):
                await _run_extract(ExtractRequest(url="https://yt.com/v=x", opts={}))


class TestProbeSessionSharing:
    """The probe holds one process-wide session. It pools nothing (the body goes
    unread), so what these pin is the lifecycle: reuse, replacement and close."""

    async def test_probe_session_is_reused(self) -> None:
        import src.youtube as youtube

        first = youtube._get_probe_session()
        second = youtube._get_probe_session()
        assert first is second
        await youtube.close_probe_session()

    async def test_close_clears_the_global(self) -> None:
        import src.youtube as youtube

        session = youtube._get_probe_session()
        await youtube.close_probe_session()
        assert youtube._probe_session is None
        assert session.closed

    async def test_a_closed_session_is_replaced(self) -> None:
        """The tests' own cleanup closes this session without going through
        close_probe_session(), so the next probe must rebuild rather than raise.
        Scoped to an explicit close: a session whose event loop died still reports
        `closed == False`, so this check cannot see that one."""
        import src.youtube as youtube

        first = youtube._get_probe_session()
        await first.close()
        second = youtube._get_probe_session()
        assert second is not first
        await youtube.close_probe_session()

    async def test_close_without_a_session_is_a_noop(self) -> None:
        import src.youtube as youtube

        await youtube.close_probe_session()
        await youtube.close_probe_session()  # must not raise

    async def test_a_probe_after_close_does_not_rebuild(self) -> None:
        """close() is followed by a span flush that yields the loop for up to 30s,
        and nothing tears the players down first — so the playback loop can reach a
        probe after this ran. Rebuilding there strands a session nothing closes."""
        import src.youtube as youtube

        youtube._get_probe_session()
        await youtube.close_probe_session()

        with pytest.raises(youtube.ProbeSessionClosed):
            youtube._get_probe_session()
        assert youtube._probe_session is None

    async def test_a_probe_after_close_is_unconfirmed_not_an_error(self) -> None:
        """Shutdown is not a probe defect: it must not take the ERROR arm, and it
        must not answer DEAD — that would drop a cache entry on the way out."""
        import src.youtube as youtube

        await youtube.close_probe_session()
        assert await _probe_stream_url("https://cdn/x") is StreamProbe.UNCONFIRMED

    async def test_probe_session_carries_a_backstop_timeout(self) -> None:
        """Nothing else exercises the constructor, and a session with no timeout
        would leave any request that passes none on aiohttp's 5-minute default,
        stalling a song start behind a CDN that never answers."""
        import src.youtube as youtube
        from src import config

        session = youtube._get_probe_session()
        try:
            assert session.timeout.total == config.STREAM_PROBE_TIMEOUT_MAX_SECS
        finally:
            await youtube.close_probe_session()

    async def test_each_probe_passes_the_current_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Per request, so a bot-setting change reaches the next probe without
        rebuilding the process-wide session."""
        import src.youtube as youtube
        from src import config

        response = MagicMock(status=200)
        session = MagicMock()
        session.get = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(youtube, "_get_probe_session", lambda: session)

        assert await _probe_stream_url("https://cdn/x") is StreamProbe.PLAYABLE
        config.stream_probe_timeout_secs.set_override(0.7)
        assert await _probe_stream_url("https://cdn/x") is StreamProbe.PLAYABLE
        totals = [c.kwargs["timeout"].total for c in session.get.call_args_list]
        assert totals == [config.stream_probe_timeout_secs.baseline, 0.7]

    async def test_probe_connector_is_unbounded(self) -> None:
        """One connector serves every guild now. aiohttp's default limit of 100
        would queue the 101st probe against its own 2s budget and report a healthy
        URL as UNCONFIRMED — which _unconfirmed_streak then counts process-wide."""
        import src.youtube as youtube

        session = youtube._get_probe_session()
        try:
            assert session.connector is not None
            assert session.connector.limit == 0
        finally:
            await youtube.close_probe_session()

    async def test_probe_session_keeps_no_cookies(self) -> None:
        """One session serves every guild, and `-play <any url>` reaches it via the
        generic extractor — so a default CookieJar would let one guild set a
        `Domain=com` cookie (aiohttp applies no public-suffix check) that is then
        replayed to googlevideo for everyone until restart. Enough cookie bytes
        turns every probe into a 400, which maps to DEAD, drops the cache entry and
        burns the re-extraction. Nothing self-heals: probe_path_looks_broken()
        watches UNCONFIRMED streaks and a DEAD verdict resets that counter."""
        import src.youtube as youtube

        session = youtube._get_probe_session()
        try:
            hostile = SimpleCookie()
            hostile["pwn"] = "AAAA"
            hostile["pwn"]["domain"] = "com"
            hostile["pwn"]["path"] = "/"
            session.cookie_jar.update_cookies(hostile, URL("https://evil.com/x"))

            assert len(session.cookie_jar) == 0
            replayed = session.cookie_jar.filter_cookies(
                URL("https://rr3---sn-4g5e6nez.googlevideo.com/videoplayback")
            )
            assert dict(replayed) == {}
        finally:
            await youtube.close_probe_session()


class TestPrefetchWarmSlot:
    """The bound on enqueue-time stream warms."""

    async def test_a_burst_of_warms_cannot_hold_every_worker(self) -> None:
        """One warm spawns per enqueued song, so a paste burst is N of them against
        a four-worker pool. The bound is what keeps a worker free for the in-band
        resolve another guild's playback loop is parked on."""
        from src.youtube import prefetch_warm_slot, ytdlp_pool

        slots = max(1, ytdlp_pool.max_workers // 2)
        assert slots < ytdlp_pool.max_workers, "a bound that holds the pool is no bound"

        sem = prefetch_warm_slot()
        for _ in range(slots):
            await sem.acquire()
        blocked = asyncio.create_task(sem.acquire())
        await asyncio.sleep(0)
        try:
            assert not blocked.done()
        finally:
            blocked.cancel()
            for _ in range(slots):
                sem.release()

    async def test_one_slot_serves_every_caller_on_the_loop(self) -> None:
        """A per-call semaphore would bound nothing."""
        from src.youtube import prefetch_warm_slot

        assert prefetch_warm_slot() is prefetch_warm_slot()


class TestTheProbeSessionDoesNotRequoteRedirects:
    """aiohttp parses Location as URL(loc, encoded=not requote_redirect_url), so the
    default undoes the pre-encoding on the redirect leg — and an HLS manifest signs
    parameters inside its own path, which googlevideo then 403s."""

    async def test_the_session_is_built_with_requoting_off(self) -> None:
        import src.youtube as yt

        yt._probe_session = None
        captured: dict[str, Any] = {}

        class _Session:
            closed = False

            def __init__(self, **kwargs: Any) -> None:
                captured.update(kwargs)

        with patch("aiohttp.ClientSession", new=_Session):
            yt._get_probe_session()

        yt._probe_session = None
        assert captured["requote_redirect_url"] is False


class TestTheFlatMapperDeclinesWhatItCannotDescribe:
    """Every decline falls through to the full path, which answers the query
    properly — a bad QueueObject is cached for an hour and never repaired."""

    def _entry(self, **over: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "id": "abc123",
            "title": "A Song",
            "duration": 240,
            "uploader": "Chan",
        }
        base.update(over)
        return base

    def _map(self, entry: dict[str, Any], author: MagicMock) -> Any:
        from src.youtube import _queue_object_from_flat_entry

        return _queue_object_from_flat_entry(
            cast(Any, entry),
            author,
            query_source="search",
            **_ANALYTICS,
            user_input=None,
            source_id="",
            collection_id="",
        )

    def test_a_titleless_entry_declines(self, mock_author: MagicMock) -> None:
        """Falling back to the id caches a raw video id as the song's title — card,
        queue entry and play_history — and _enrich_queueobject deliberately does not
        back-fill titles, so nothing ever corrects it."""
        assert self._map(self._entry(title=None), mock_author) is None
        assert self._map(self._entry(title=""), mock_author) is None

    def test_a_zero_duration_declines(self, mock_author: MagicMock) -> None:
        """`is None` accepted 0, which renders a 0:00 card and stands for an hour."""
        assert self._map(self._entry(duration=0), mock_author) is None

    def test_a_collection_entry_declines(self, mock_author: MagicMock) -> None:
        """Every flat entry is `_type: "url"`, playlists and channels included, so
        the extractor key is the only thing separating a video from a collection
        whose id would be spliced into a watch URL."""
        assert (
            self._map(
                self._entry(id="PLabc123", ie_key="YoutubeTab", duration=9000),
                mock_author,
            )
            is None
        )

    def test_an_ordinary_video_still_maps(self, mock_author: MagicMock) -> None:
        """The guards must not refuse the case they exist to let through — with or
        without an ie_key, which not every entry shape carries."""
        for entry in (self._entry(), self._entry(ie_key="Youtube")):
            qobj = self._map(entry, mock_author)
            assert qobj is not None
            assert qobj.webpage_url == "https://www.youtube.com/watch?v=abc123"
            assert qobj.title == "A Song"


class TestTheProbeTargetIsEncodedOnlyWhenItIsAlreadyValid:
    """encoded=True stops yarl decoding the %3D/%3B an HLS manifest signs inside its
    path — and validates nothing, so a URL that genuinely needs quoting would go
    into the request line raw and earn a 400 for a stream ffmpeg would have played."""

    def test_a_signed_hls_path_is_left_alone(self) -> None:
        from src.youtube import _probe_target

        url = "https://r2.googlevideo.com/videoplayback/sgoap/gir%3Dyes%3Bitag%3D140/f.m3u8"
        assert str(_probe_target(url)) == url

    def test_a_url_needing_quotes_is_quoted(self) -> None:
        from src.youtube import _probe_target

        assert " " not in str(_probe_target("https://host.example/a b/c"))
        assert str(_probe_target("https://host.example/\u00fcni")).isascii()


class TestTheHostGuard:
    """The bot's half of the host policy (src/hostguard.py, whose own tests drive
    both guards against real sockets): which pool and session carry it, what a
    refusal does to a probe, and what a refused link tells the user.
    See docs/ARCHITECTURE.md#fetch-host-policy."""

    def test_the_extraction_pool_guards_its_workers(self) -> None:
        """The autouse seam replaces the module's pool, so the flag is read off the
        function that builds it, which TestYtPlaylistProgress checks the module uses."""
        assert youtube.build_extraction_pool()._guard_hosts is True

    def test_the_sidecar_url_yt_dlp_is_given_is_the_one_the_guard_exempts(self) -> None:
        assert youtube._EXTRACTOR_ARGS["youtubepot-bgutilhttp"]["base_url"] == [
            config.POT_PROVIDER_URL
        ]

    async def test_the_probe_session_is_guarded(self) -> None:
        session = youtube._get_probe_session()
        assert isinstance(session.connector, hostguard.GuardedConnector)

    @pytest.mark.parametrize(
        "url",
        ["", "file:///etc/passwd", "rtsp://cam.test/live", "concat:http://a|http://b"],
    )
    async def test_a_media_url_that_is_not_http_is_dead_without_a_request(
        self, url: str
    ) -> None:
        """ffmpeg opens these schemes on the bot's own host; aiohttp cannot."""
        with patch("src.youtube._get_probe_session") as get_session:
            assert await _probe_stream_url(url) is StreamProbe.DEAD
        get_session.assert_not_called()

    async def test_a_loopback_media_url_is_dead_on_the_real_session(self) -> None:
        """Port 9 has no listener: an unguarded session would be refused by the
        OS, which is UNCONFIRMED, and an UNCONFIRMED fresh URL is played."""
        assert await _probe_stream_url("http://127.0.0.1:9/a.mp3") is StreamProbe.DEAD

    @pytest.mark.parametrize("host", ["127.1", "2130706433"])
    async def test_a_legacy_numeric_host_is_dead_on_the_real_session(
        self, host: str
    ) -> None:
        """aiohttp refuses these spellings outright, and ffmpeg's resolver would
        read them as 127.0.0.1: a URL the guard never judged must not be played."""
        assert await _probe_stream_url(f"http://{host}:9/a.mp3") is StreamProbe.DEAD

    async def test_a_refusal_is_dead_and_leaves_the_probe_streak_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refusal is a verdict on the URL; the streak measures the probe path."""
        refused = aiohttp.ClientConnectionError("cannot connect")
        refused.__cause__ = hostguard.BlockedHostError("refused")
        session = MagicMock()
        session.get.side_effect = refused
        monkeypatch.setattr(youtube, "_unconfirmed_streak", 2)

        with patch("src.youtube._get_probe_session", return_value=session):
            assert await _probe_stream_url("http://cdn.test/a") is StreamProbe.DEAD
        assert youtube._unconfirmed_streak == 2

    async def test_an_ordinary_connect_failure_is_still_unconfirmed(self) -> None:
        session = MagicMock()
        session.get.side_effect = aiohttp.ClientConnectionError("reset")
        with patch("src.youtube._get_probe_session", return_value=session):
            assert await _probe_stream_url("http://cdn.test/a") is (
                StreamProbe.UNCONFIRMED
            )

    def test_a_refused_extraction_tells_the_user_why(self) -> None:
        """Classified in the worker, where the chain still holds the guard's error;
        the user line names no address."""
        import sys

        try:
            try:
                raise hostguard.BlockedHostError("refused nas.lan: 10.0.0.5 ...")
            except OSError as e:
                raise youtube_dl_utils.ExtractorError(
                    "Unable to download webpage", cause=e
                ) from e
        except youtube_dl_utils.ExtractorError:
            wrapped = DownloadError("ERROR: Unable to download webpage", sys.exc_info())  # type: ignore[arg-type]
        fake_ydl = MagicMock()
        fake_ydl.extract_info.side_effect = wrapped

        with patch("src.youtube.youtube_dl.YoutubeDL", return_value=fake_ydl):
            with pytest.raises(youtube.ExtractionError) as caught:
                _ytdlp_extract(
                    ExtractRequest(url="http://nas.lan/", opts=_YTDL_STREAM_OPTS)
                )

        assert caught.value.blocked_host is True
        assert caught.value.user_message == hostguard.REFUSAL
        assert "10.0.0.5" not in caught.value.user_message

    def test_any_other_failure_is_not_a_refusal(self) -> None:
        error = youtube._classify_ytdlp_error(DownloadError("ERROR: Private video"))
        assert error.blocked_host is False


class _FakeProgressQueue:
    """Stands in for the worker's multiprocessing.Queue."""

    def __init__(self, error: Optional[Exception] = None) -> None:
        self.puts: list[Any] = []
        self._error = error

    def put_nowait(self, item: Any) -> None:
        if self._error is not None:
            raise self._error
        self.puts.append(item)


@pytest.fixture
def worker_queue(monkeypatch: pytest.MonkeyPatch) -> _FakeProgressQueue:
    queue = _FakeProgressQueue()
    monkeypatch.setattr(ytdlp_pool_module, "_PROGRESS_Q", queue)
    return queue


class TestCountEntry:
    """yt-dlp's match_filter, as a progress hook.

    The failure to pin hardest: a return value that is not None makes yt-dlp SKIP
    that entry — falsy values included, because _match_entry tests `is not None`
    (YoutubeDL.py:1664). Measured on a 4-entry playlist: `return ""` kept 0 of 4
    while the command still reported success. Every assertion here is `is None`;
    `assert not ret` passes while every song is silently gone.
    """

    @pytest.mark.parametrize(
        "info",
        [
            {},
            {"_type": "url", "url": "https://yt.com/v=1", "playlist_index": 1},
            {"id": "abc", "title": "T", "playlist_index": 40},
            {"playlist_count": 1671, "playlist": "Mix"},
            {"playlist_index": None},
        ],
        ids=["empty", "flat-entry", "counted-entry", "playlist-infodict", "no-index"],
    )
    def test_it_returns_none_for_every_entry_shape(
        self, info: dict[str, Any], worker_queue: _FakeProgressQueue
    ) -> None:
        assert youtube._count_entry("rid", info, incomplete=True) is None

    def test_the_playlist_infodict_carries_the_header_count(
        self, worker_queue: _FakeProgressQueue
    ) -> None:
        """YoutubeDL.py:2088, once, before any entry. It is the only way the count
        _tab.py:793 read off page 1 reaches the parent before the walk ends — the
        pool future does not return until every continuation has been fetched."""
        youtube._count_entry("rid", {"playlist_count": 1671}, incomplete=True)

        assert worker_queue.puts == [("rid", 0, 1671)]

    def test_a_collection_with_no_header_count_reports_none(
        self, worker_queue: _FakeProgressQueue
    ) -> None:
        """Mixes, radio lists and channel tabs have no count at all, so `total is
        None` is a supported steady state rather than a transient one."""
        youtube._count_entry("rid", {"playlist": "Mix"}, incomplete=True)

        assert worker_queue.puts == [("rid", 0, None)]

    def test_only_every_nth_entry_is_reported(
        self, worker_queue: _FakeProgressQueue
    ) -> None:
        """The bar has ten cells, so at 1,671 tracks one cell is 167 entries and
        nothing on screen can tell 25 from 1 — while the queue's _wlock is shared
        across workers and one write per entry is 1,671 of them."""
        for index in range(1, 76):
            youtube._count_entry("rid", {"playlist_index": index}, incomplete=True)

        assert worker_queue.puts == [
            ("rid", 25, None),
            ("rid", 50, None),
            ("rid", 75, None),
        ]

    def test_the_index_is_the_progress_value_not_a_call_count(
        self, worker_queue: _FakeProgressQueue
    ) -> None:
        """_match_entry is reachable from three sites for one playlist, and only
        :2161 carries an index. Reading the index rather than counting calls is
        what keeps a naive counter from reporting 3,343/1,671."""
        youtube._count_entry("rid", {"playlist_index": 100}, incomplete=True)
        youtube._count_entry("rid", {"playlist_index": 100}, incomplete=True)

        assert worker_queue.puts == [("rid", 100, None), ("rid", 100, None)]

    def test_a_zero_entry_playlist_counts_zero(
        self, worker_queue: _FakeProgressQueue
    ) -> None:
        youtube._count_entry("rid", {"playlist_count": 0}, incomplete=True)

        assert worker_queue.puts == [("rid", 0, 0)]

    def test_a_queue_that_raises_still_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """yt-dlp does not wrap match_filter, so a queue.Full or a closed queue
        would escape extract_info as a RemoteCallError and tell the user the
        playlist could not be fetched — by a progress bug."""
        monkeypatch.setattr(
            ytdlp_pool_module, "_PROGRESS_Q", _FakeProgressQueue(RuntimeError("full"))
        )

        with caplog.at_level(logging.WARNING):
            assert (
                youtube._count_entry("rid", {"playlist_index": 25}, incomplete=True)
                is None
            )

        assert "progress queue put failed" in caplog.text
        assert "RuntimeError('full')" in caplog.text

    def test_a_wedged_queue_warns_once_not_once_per_entry(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A queue whose write lock died with a worker fails every later put of
        the walk — ~220 puts for one large playlist."""
        wedged = _FakeProgressQueue(RuntimeError("full"))
        monkeypatch.setattr(ytdlp_pool_module, "_PROGRESS_Q", wedged)

        with caplog.at_level(logging.WARNING):
            for index in (25, 50, 75):
                youtube._count_entry("rid", {"playlist_index": index}, incomplete=True)
            monkeypatch.setattr(
                ytdlp_pool_module, "_PROGRESS_Q", _FakeProgressQueue(RuntimeError("x"))
            )
            youtube._count_entry("rid", {"playlist_index": 25}, incomplete=True)

        # One for the wedged queue, one for the next generation's.
        assert caplog.text.count("progress queue put failed") == 2

    def test_without_a_queue_it_is_inert(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The suite's autouse fixture supplies its own executor_factory, so
        _worker_init never runs and the global is never set."""
        monkeypatch.setattr(ytdlp_pool_module, "_PROGRESS_Q", None)

        assert (
            youtube._count_entry("rid", {"playlist_index": 25}, incomplete=True) is None
        )


class TestPlaylistOpts:
    def test_without_a_card_the_shared_constant_is_handed_through_untouched(
        self,
    ) -> None:
        """No card watching, no behaviour change: the extraction is byte-for-byte
        what it has always been."""
        assert youtube._playlist_opts(None) is youtube._YTDL_PLAYLIST_OPTS

    def test_with_a_card_it_is_a_copy_carrying_the_streaming_hook(self) -> None:
        opts = youtube._playlist_opts("rid")

        assert opts is not youtube._YTDL_PLAYLIST_OPTS
        assert opts["lazy_playlist"] is True
        assert callable(opts["match_filter"])
        # The constant is a module-level shared dict: mutating it would leak one
        # guild's callback into another guild's extraction.
        assert "match_filter" not in youtube._YTDL_PLAYLIST_OPTS
        assert "lazy_playlist" not in youtube._YTDL_PLAYLIST_OPTS

    def test_lazy_playlist_is_required_not_optional(self) -> None:
        """Without it YoutubeDL.py:2100 materialises the generator — every
        continuation page fetched — before the per-entry loop runs, so the hook
        fires in one burst after the network is over and the bar jumps 0 to 100%
        in a single frame. It also removes the second, indexless call site."""
        assert youtube._playlist_opts("rid").get("lazy_playlist") is True

    def test_none_of_the_flags_that_fight_lazy_are_set(self) -> None:
        """playlistreverse/playlistrandom warn under lazy, and 'playlist-index' in
        compat_opts changes indexing. Re-check this if the opts profile grows."""
        opts = youtube._playlist_opts("rid")
        assert not opts.get("playlistreverse")
        assert not opts.get("playlistrandom")
        assert "playlist-index" not in (opts.get("compat_opts") or ())

    def test_the_callback_survives_pickling(self) -> None:
        """Nothing in the suite pickles — the autouse fixture runs extraction on a
        thread pool — so an unpicklable callable (a lambda, a closure, a bound
        method) would pass `just check` and break only inside a container."""
        restored = pickle.loads(
            pickle.dumps(youtube._playlist_opts("rid")["match_filter"])
        )

        assert restored.func is youtube._count_entry
        assert restored.args == ("rid",)


class TestProgressSubscription:
    """Progress is keyed on the EXTRACTION, not the requester: _extract_once
    single-flights on the URL, so the second caller of one playlist issues no
    request of its own and would otherwise watch a frozen card beside a moving
    one — identical inputs, opposite experience."""

    def test_every_card_on_one_extraction_gets_the_report(self) -> None:
        first: list[Any] = []
        second: list[Any] = []

        with (
            youtube._progress_subscription("key", lambda d, t: first.append((d, t))),
            youtube._progress_subscription("key", lambda d, t: second.append((d, t))),
        ):
            youtube._publish_progress(("key", 25, 1671))

        assert first == [(25, 1671)] == second

    def test_leaving_unsubscribes_and_the_registry_empties(self) -> None:
        seen: list[Any] = []
        with youtube._progress_subscription("key", lambda d, t: seen.append(d)):
            pass

        youtube._publish_progress(("key", 25, None))

        assert seen == []
        assert "key" not in youtube._PROGRESS_SUBSCRIBERS

    def test_one_failing_subscriber_does_not_stop_the_others(self) -> None:
        seen: list[Any] = []

        def _boom(done: int, total: Optional[int]) -> None:
            raise RuntimeError("card is gone")

        with (
            youtube._progress_subscription("key", _boom),
            youtube._progress_subscription("key", lambda d, t: seen.append(d)),
        ):
            youtube._publish_progress(("key", 7, None))

        assert seen == [7]

    def test_a_malformed_message_is_dropped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            youtube._publish_progress("not a tuple")
            youtube._publish_progress(("key", 1))

        assert caplog.text.count("malformed progress message") == 2

    def test_a_message_for_nobody_is_dropped(self) -> None:
        youtube._publish_progress(("nobody", 1, None))


class TestYtPlaylistProgress:
    async def test_the_worker_key_and_the_subscription_key_are_the_same(
        self, mock_author: MagicMock
    ) -> None:
        """The whole phase-3 chain in one assertion. The key the opts hand the
        worker through match_filter and the key the card subscribes under are
        minted separately, so a mismatch is silent: extraction succeeds, the
        playlist queues, and the bar never moves."""
        seen: list[tuple[int, Optional[int]]] = []

        async def _extract(request: Any) -> dict[str, Any]:
            # What the worker would carry: _count_entry is armed with the key.
            request_id = request.opts["match_filter"].args[0]
            youtube._publish_progress((request_id, 7, 100))
            return {"entries": []}

        with patch.object(youtube, "_run_extract", new=_extract):
            await YTDL.yt_playlist(
                "https://www.youtube.com/playlist?list=PLkeymatch",
                mock_author,
                query_source="youtube.com",
                queued_at=0.0,
                queue_position=0,
                user_input="https://www.youtube.com/playlist?list=PLkeymatch",
                on_progress=lambda done, total: seen.append((done, total)),
                collection_id="",
            )

        assert seen == [(7, 100)]

    def test_count_entry_through_a_real_youtubedl(self) -> None:
        """The two load-bearing facts live only in comments citing yt-dlp line
        numbers, and both are silent when wrong: a non-None return drops entries,
        and the per-entry site fires only for an entry check_filter() calls
        is_single_video. Driven through the real YoutubeDL, offline."""
        from yt_dlp import YoutubeDL

        published: list[tuple[str, int, Optional[int]]] = []

        class _Q:
            def put_nowait(self, message: Any) -> None:
                published.append(message)

        entries = [
            {
                "_type": "url",
                # ie_key selects the extractor check_filter asks, and the URL is
                # what it parses. An eleven-char id, or _VALID_URL rejects it.
                "ie_key": "Youtube",
                "id": "abcdefghijk",
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "title": f"T{n}",
            }
            for n in range(60)
        ]
        playlist: Any = {
            "_type": "playlist",
            "id": "PLreal",
            "title": "Real",
            "entries": entries,
            "playlist_count": 60,
            "extractor": "youtube:tab",
            "extractor_key": "YoutubeTab",
            "webpage_url": "https://www.youtube.com/playlist?list=PLreal",
        }

        with patch.object(
            ytdlp_pool_module, "worker_progress_queue", return_value=_Q()
        ):
            # Any at the yt-dlp boundary, like every other call into it here.
            opts: Any = {
                **youtube._playlist_opts("rid"),
                "quiet": True,
                "extract_flat": True,
            }
            with YoutubeDL(opts) as ydl:
                result: Any = ydl.process_ie_result(playlist, download=False)

        # Nothing was dropped: a non-None return would silently eat entries, and
        # a non-None at the PLAYLIST-level call eats the whole playlist.
        assert len(result["entries"]) == 60
        # The header count arrives first, indexless, before any entry.
        assert published[0] == ("rid", 0, 60)
        # Then every _PROGRESS_EVERY-th index, in walk order.
        assert [d for _, d, _ in published[1:]] == [25, 50]

    def test_the_per_entry_hook_needs_a_video_shaped_id(self) -> None:
        """is_single_video parses the id against _VALID_URL, so an entry shape
        yt-dlp stops recognising zeroes the bar with extraction still green. This
        is the failure mode; the test above is the working one."""
        from yt_dlp import YoutubeDL

        published: list[Any] = []

        class _Q:
            def put_nowait(self, message: Any) -> None:
                published.append(message)

        entries = [
            {
                "_type": "url",
                "ie_key": "Youtube",
                "id": "short",
                "url": "https://x/y",
                "title": f"T{n}",
            }
            for n in range(60)
        ]
        playlist: Any = {
            "_type": "playlist",
            "id": "PLshort",
            "entries": entries,
            "extractor": "youtube:tab",
            "extractor_key": "YoutubeTab",
            "webpage_url": "https://www.youtube.com/playlist?list=PLshort",
        }
        with patch.object(
            ytdlp_pool_module, "worker_progress_queue", return_value=_Q()
        ):
            # Any at the yt-dlp boundary, like every other call into it here.
            opts: Any = {
                **youtube._playlist_opts("rid"),
                "quiet": True,
                "extract_flat": True,
            }
            with YoutubeDL(opts) as ydl:
                result: Any = ydl.process_ie_result(playlist, download=False)

        assert len(result["entries"]) == 60  # still all queued
        assert [d for _, d, _ in published[1:]] == []  # and no per-entry report

    async def test_a_subscriber_leaving_mid_publish_does_not_break_the_rest(
        self,
    ) -> None:
        """_publish_progress runs on the drain thread and the subscriber list is
        mutated from the event loop, so it iterates a copy."""
        seen: list[int] = []
        first_report: list[Any] = []

        def _leaver(done: int, _total: Optional[int]) -> None:
            youtube._PROGRESS_SUBSCRIBERS["k"].remove(first_report[0])

        def _stayer(done: int, _total: Optional[int]) -> None:
            seen.append(done)

        first_report.append(_leaver)
        with youtube._progress_subscription("k", _leaver):
            with youtube._progress_subscription("k", _stayer):
                youtube._publish_progress(("k", 3, 9))
        assert seen == [3]

    def test_a_malformed_request_id_is_refused(self) -> None:
        """The guard has to cover the LOOKUP, not just the unpack: an unhashable
        id raises TypeError out of dict.get, on the drain thread, where it kills
        progress for the life of the executor."""
        youtube._publish_progress(([], 1, 2))
        youtube._publish_progress(("only-two", 1))

    def test_the_module_pool_is_built_with_a_progress_sink(self) -> None:
        """The autouse seam swaps the module's pool for a thread-backed one before
        any test sees it, so the wiring is read off build_extraction_pool, and the
        source is checked to build the module's pool through it. Without the sink
        the worker's queue is drained into nothing and every bar is indeterminate."""
        import ast

        assert youtube.build_extraction_pool()._progress_sink is not None
        tree = ast.parse(pathlib.Path(youtube.__file__).read_text())
        calls = [
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "ytdlp_pool" for t in node.targets
            )
            and isinstance(node.value, ast.Call)
        ]
        assert calls, "module-level ytdlp_pool assignment not found"
        func = calls[0].func
        assert isinstance(func, ast.Name) and func.id == "build_extraction_pool"

    async def test_no_card_means_the_extraction_is_unchanged(
        self, mock_author: MagicMock
    ) -> None:
        with patch.object(
            youtube, "_extract_once", new=AsyncMock(return_value={"entries": []})
        ) as extract:
            await YTDL.yt_playlist(
                "https://www.youtube.com/playlist?list=PL1",
                mock_author,
                query_source="youtube.com",
                queued_at=0.0,
                queue_position=0,
                user_input="https://www.youtube.com/playlist?list=PL1",
                collection_id="",
            )

        opts = extract.call_args.args[1].opts
        assert opts is youtube._YTDL_PLAYLIST_OPTS

    async def test_a_card_arms_the_hook_and_subscribes_to_it(
        self, mock_author: MagicMock
    ) -> None:
        seen: list[Any] = []

        async def _extract(key: str, request: Any, **_: Any) -> dict[str, Any]:
            # The worker's messages, replayed from where the drain thread would.
            youtube._publish_progress((key, 0, 1671))
            youtube._publish_progress((key, 25, None))
            return {"entries": []}

        with patch.object(youtube, "_extract_once", new=_extract):
            await YTDL.yt_playlist(
                "https://www.youtube.com/playlist?list=PL1",
                mock_author,
                query_source="youtube.com",
                queued_at=0.0,
                queue_position=0,
                user_input="https://www.youtube.com/playlist?list=PL1",
                on_progress=lambda d, t: seen.append((d, t)),
                collection_id="",
            )

        assert seen == [(0, 1671), (25, None)]
        assert youtube._PROGRESS_SUBSCRIBERS == {}


class TestEbur128Summary:
    """ffmpeg prints the summary once, at info level, after the stream ends."""

    _CAPTURED = (
        "[Parsed_ebur128_0 @ 0x14f6069b0] Summary:\n"
        "\n"
        "  Integrated loudness:\n"
        "    I:         -19.7 LUFS\n"
        "    Threshold: -30.4 LUFS\n"
        "\n"
        "  Loudness range:\n"
        "    LRA:         8.2 LU\n"
        "    Threshold: -34.6 LUFS\n"
        "    LRA low:   -25.1 LUFS\n"
        "    LRA high:  -16.9 LUFS\n"
        "\n"
        "  True peak:\n"
        "    Peak:       -3.8 dBFS\n"
    )

    def test_the_captured_block_parses(self) -> None:
        assert parse_ebur128_summary(self._CAPTURED) == Loudness(i=-19.7, peak=-3.8)

    def test_nothing_printed_is_not_a_level(self) -> None:
        assert parse_ebur128_summary("") is None

    def test_a_half_written_summary_is_not_a_level(self) -> None:
        """What a scan killed mid-stream leaves behind."""
        assert parse_ebur128_summary("    I:         -19.7 LUFS\n") is None

    def test_a_number_the_pattern_accepts_and_float_refuses_is_not_a_level(
        self,
    ) -> None:
        """`[\\d.]+` admits `-.` and `1.2.3`, which float() refuses. A level is an
        improvement to a play, so an unreadable one plays at its own."""
        for value in ("-.", "1.2.3", ".."):
            summary = f"  I:  {value} LUFS\n  Peak:  -3.0 dBFS\n"
            assert youtube._LOUDNESS_LINE.findall(summary)[0] == ("I", value)
            assert parse_ebur128_summary(summary) is None

    def test_the_last_match_wins_so_the_summary_beats_the_frames(self) -> None:
        """`framelog=info` prints the same two words per frame and the summary LAST.
        The pick is a dict comprehension, which keeps the last of a repeated key."""
        summary = (
            "  I:  -30.0 LUFS\n  Peak:  -20.0 dBFS\n"
            "  I:  -14.1 LUFS\n  Peak:   -0.9 dBFS\n"
        )
        assert parse_ebur128_summary(summary) == Loudness(i=-14.1, peak=-0.9)

    def test_the_per_frame_log_is_not_mistaken_for_the_summary(self) -> None:
        """`framelog=quiet` suppresses it, but the words are the same, and a
        per-frame M/I line is an instantaneous reading rather than the whole song."""
        frame = "[Parsed_ebur128_0 @ 0x1] t: 1.9 TARGET:-23 M: -22.0 S: -22.5 I: -21.9 LUFS  LRA: 0.9 LU"
        assert parse_ebur128_summary(frame) is None


# What ffmpeg prints for one measured song: TestEbur128Summary's captured summary.
_SUMMARY = TestEbur128Summary._CAPTURED.encode()


def _refusing(why: str) -> Callable[..., Awaitable[Any]]:
    """A stand-in that fails the test if called: `why` it must not run."""

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(why)

    return refuse


class TestNormalizeGain:
    """The gain that puts a song on the target, and the clamp that keeps a field
    recording from being amplified into the room."""

    def test_a_song_on_the_target_is_not_moved(self) -> None:
        assert normalize_gain_db(_LOUDNESS_TARGET_LUFS) == 0.0

    def test_a_quiet_song_is_raised(self) -> None:
        assert normalize_gain_db(-19.7) == pytest.approx(5.7)

    def test_a_loud_song_is_lowered(self) -> None:
        assert normalize_gain_db(-8.0) == pytest.approx(-6.0)

    def test_the_clamp_is_twenty_down_and_twelve_up(self) -> None:
        """Asserting against the constant itself passes for any value, and these two
        bound how far a mastering error can move a room."""
        assert _LOUDNESS_GAIN_CLAMP_DB == (-20.0, 12.0)

    def test_a_silent_recording_is_clamped(self) -> None:
        assert normalize_gain_db(-60.0) == (_LOUDNESS_GAIN_CLAMP_DB[1])

    def test_a_mastering_error_is_clamped_the_other_way(self) -> None:
        assert normalize_gain_db(6.0) == (_LOUDNESS_GAIN_CLAMP_DB[0])


class TestLoudnessFilters:
    """What each mode contributes to the chain, and in what order. The order is the
    invariant: a ceiling has to apply to the signal the listener receives."""

    def test_off_emits_nothing_so_the_copy_path_survives(self) -> None:
        """The only mode that can stay bit-exact: any filtergraph refuses
        `-c:a copy`, so OFF has to produce an EMPTY list, not a no-op filter."""
        assert _audio_filters(1.0, LoudnessMode.OFF, None) == []

    def test_peak_is_the_limiter_alone(self) -> None:
        assert _audio_filters(1.0, LoudnessMode.PEAK, None) == [_PEAK_LIMITER]

    def test_peak_ignores_a_gain_it_was_handed(self) -> None:
        """A measured gain belongs to NORMALIZE. PEAK caps peaks and moves nothing."""
        assert _audio_filters(1.0, LoudnessMode.PEAK, -6.0) == [_PEAK_LIMITER]

    def test_normalize_is_the_gain_then_the_ceiling(self) -> None:
        assert _audio_filters(1.0, LoudnessMode.NORMALIZE, -6.0) == [
            "volume=-6.0dB",
            _PEAK_LIMITER,
        ]

    def test_volume_leads_the_chain(self) -> None:
        """A guild at 200% is capped AFTER its gain, or the ceiling describes a
        signal nobody receives."""
        assert _audio_filters(2.0, LoudnessMode.NORMALIZE, 3.0) == [
            "volume=2.0",
            "volume=3.0dB",
            _PEAK_LIMITER,
        ]

    def test_normalize_without_a_measurement_still_takes_the_ceiling(self) -> None:
        """A scan that failed or timed out leaves the song at its own level rather
        than unplayed."""
        assert _audio_filters(1.0, LoudnessMode.NORMALIZE, None) == [_PEAK_LIMITER]

    def test_the_limiter_disables_auto_levelling(self) -> None:
        """alimiter auto-levels its output by default, which would RAISE a quiet
        song — the opposite of the setting's purpose. `latency=1` is what keeps it
        transparent below the ceiling instead of shifting every sample by its 5 ms
        lookahead; the ffmpeg tier measures both halves."""
        assert "level=disabled" in _PEAK_LIMITER
        assert "latency=1" in _PEAK_LIMITER


class _ScanChild:
    """ffmpeg as a scan drives it: stderr that reaches EOF when the child ends, a
    SIGINT that ends it having printed `on_stop` (or is ignored when that is None),
    and a kill that ends it having printed nothing. A `piped` child reads stdin and
    ends when that closes, as the real one does; `hangs` never ends on its own."""

    def __init__(
        self,
        stderr: bytes = b"",
        *,
        hangs: bool = False,
        piped: bool = False,
        on_stop: Optional[bytes] = None,
        signals_to_stop: int = 1,
    ) -> None:
        self.returncode: Optional[int] = None
        self.printed = stderr
        self.on_stop = on_stop
        self.signals_to_stop = signals_to_stop
        self.ended = asyncio.Event()
        if not hangs and not piped:
            self.ended.set()
        self.stdin: Any = (
            _Stdin(on_close=None if hangs else self.ended.set) if piped else None
        )
        # (argv, kwargs) of every spawn that answered with this child.
        self.spawns: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.stderr = MagicMock()
        self.stderr.read = self._read
        self.stderr.readline = self._readline
        self.kill = MagicMock(side_effect=self._killed)
        self.send_signal = MagicMock(side_effect=self._signalled)
        # What readline() has handed out; read() returns the rest.
        self.consumed = 0

    async def _read(self) -> bytes:
        await self.ended.wait()
        return self.printed[self.consumed :]

    async def _readline(self) -> bytes:
        """The input header is printed before any audio is read, so a line that is
        there already is handed out before the child ends."""
        if b"\n" not in self.printed[self.consumed :]:
            await self.ended.wait()
        end = self.printed.find(b"\n", self.consumed)
        end = len(self.printed) if end < 0 else end + 1
        line = self.printed[self.consumed : end]
        self.consumed = end
        return line

    async def wait(self) -> int:
        await self.ended.wait()
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def _killed(self) -> None:
        self.returncode = -9
        self.printed = b""
        self.ended.set()

    def _signalled(self, _signal: int) -> None:
        self.signals_to_stop -= 1
        if self.on_stop is not None and self.signals_to_stop <= 0:
            self.printed = self.on_stop
            self.returncode = 255
            self.ended.set()

    def spawner(self) -> Callable[..., Awaitable[_ScanChild]]:
        """The create_subprocess_exec that answers with this child."""

        async def spawn(*args: Any, **kwargs: Any) -> _ScanChild:
            self.spawns.append((args, kwargs))
            return self

        return spawn

    @property
    def argv(self) -> list[Any]:
        """What the last spawn asked ffmpeg to run."""
        return list(self.spawns[-1][0])


class TestMeasureLoudness:
    """The one thing between a normalizing guild's first play of a song and its
    audio. Bounded, cached for a month, and killed by a cancellation — the prefetch
    this runs inside is cancelled by every bulk queue mutation."""

    _URL = "https://yt.com/watch?v=loud"

    @staticmethod
    def _child(
        *,
        stderr: bytes = b"",
        hangs: bool = False,
        on_stop: Optional[bytes] = None,
        signals_to_stop: int = 1,
    ) -> tuple[Any, Callable[..., Awaitable[Any]]]:
        """A stand-in for the ffmpeg child, and the create_subprocess_exec that
        answers with it."""
        process = _ScanChild(
            stderr, hangs=hangs, on_stop=on_stop, signals_to_stop=signals_to_stop
        )
        return process, process.spawner()

    async def test_a_scan_measures_and_caches(self, fake_redis: Any) -> None:
        _, spawn = self._child(stderr=_SUMMARY)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness("https://cdn/a", self._URL, fake_redis)

        assert measured == Loudness(i=-19.7, peak=-3.8)
        assert await fake_redis.get(_loudness_cache_key(self._URL)) is not None

    async def test_a_measured_level_lives_a_month(self, fake_redis: Any) -> None:
        """Documented as "remembers the answer for a month". A regression to a day
        turns a normalizing guild's cached play into a daily re-scan and a daily
        extra fetch of the song."""
        _, spawn = self._child(stderr=_SUMMARY)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            await measure_loudness("https://cdn/a", self._URL, fake_redis)

        ttl = await fake_redis.ttl(_loudness_cache_key(self._URL))
        assert youtube._LOUDNESS_TTL == 30 * 86400
        assert youtube._LOUDNESS_TTL - 10 <= ttl <= youtube._LOUDNESS_TTL

    async def test_a_cache_hit_spawns_nothing(self, fake_redis: Any) -> None:
        """The whole point of the cache: a song measured once never pays again, so a
        replay and a second guild both start immediately."""
        await cache_set(
            fake_redis, _loudness_cache_key(self._URL), {"i": -12.5, "peak": -1.2}, 60
        )

        refuse = _refusing("spawned ffmpeg for a song already measured")

        with patch("asyncio.create_subprocess_exec", new=refuse):
            measured = await measure_loudness("https://cdn/a", self._URL, fake_redis)

        assert measured == Loudness(i=-12.5, peak=-1.2)

    async def test_an_unreadable_cache_entry_is_re_measured(
        self, fake_redis: Any
    ) -> None:
        await cache_set(
            fake_redis, _loudness_cache_key(self._URL), {"i": "loud", "peak": -1.0}, 60
        )
        _, spawn = self._child(stderr=_SUMMARY)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness("https://cdn/a", self._URL, fake_redis)

        assert measured == Loudness(i=-19.7, peak=-3.8)

    async def test_a_child_that_ignores_the_stop_is_killed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dead child left behind holds a CDN connection open for the life of the
        process."""
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        monkeypatch.setattr(youtube, "_SCAN_STOP_GRACE_SECS", 0.01)
        process, spawn = self._child(hangs=True)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await asyncio.wait_for(
                measure_loudness("https://cdn/a", self._URL, None), 5
            )

        assert measured is None
        assert process.send_signal.call_args_list == [call(signal.SIGINT)] * 2
        process.kill.assert_called_once()

    async def test_a_cancelled_caller_leaves_the_scan_to_finish_and_cache(
        self, fake_redis: Any
    ) -> None:
        """Every bulk queue mutation cancels the prefetch this runs inside. The scan
        it started is the one the next play, or another guild, is waiting on."""
        process, spawn = self._child(stderr=_SUMMARY, hangs=True)
        release = process.ended
        with patch("asyncio.create_subprocess_exec", new=spawn):
            task = asyncio.ensure_future(
                measure_loudness("https://cdn/a", self._URL, fake_redis)
            )
            await settle()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            job = youtube._INFLIGHT_SCANS[_loudness_cache_key(self._URL)]
            release.set()
            assert await job == Loudness(i=-19.7, peak=-3.8)

        process.kill.assert_not_called()
        assert await fake_redis.get(_loudness_cache_key(self._URL)) is not None
        assert not youtube._INFLIGHT_SCANS

    async def test_callers_of_one_song_share_one_scan(self, fake_redis: Any) -> None:
        """Two guilds missing the cache together, or a warm and the play it ran
        ahead of: one fetch of the song, one answer for both."""
        process, spawn = self._child(stderr=_SUMMARY, hangs=True)
        release = process.ended
        with patch("asyncio.create_subprocess_exec", new=spawn):
            first = asyncio.ensure_future(
                measure_loudness("https://cdn/a", self._URL, fake_redis)
            )
            second = asyncio.ensure_future(
                measure_loudness("https://cdn/b", self._URL, fake_redis)
            )
            await settle()
            release.set()
            results = await asyncio.gather(first, second)

        assert len(process.spawns) == 1
        assert results == [Loudness(i=-19.7, peak=-3.8)] * 2

    async def test_a_caller_that_stops_waiting_plays_without_and_the_scan_caches(
        self, fake_redis: Any
    ) -> None:
        """`wait` bounds the silence before a play, not the scan: what the scan
        measures after the song started is there for its next play."""
        process, spawn = self._child(stderr=_SUMMARY, hangs=True)
        release = process.ended
        with patch("asyncio.create_subprocess_exec", new=spawn):
            assert (
                await measure_loudness(
                    "https://cdn/a", self._URL, fake_redis, wait=0.01
                )
                is None
            )
            release.set()
            await youtube._INFLIGHT_SCANS[_loudness_cache_key(self._URL)]

        assert json.loads(await fake_redis.get(_loudness_cache_key(self._URL))) == {
            "i": -19.7,
            "peak": -3.8,
        }

    async def test_a_scan_cancelled_at_shutdown_kills_its_child(self) -> None:
        """The one cancellation that reaches the scan itself. Its caller was not
        cancelled, so it is answered "no level" rather than a CancelledError it
        would read as its own."""
        process, spawn = self._child(hangs=True)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            caller = asyncio.ensure_future(
                measure_loudness("https://cdn/a", self._URL, None)
            )
            await settle()
            youtube._INFLIGHT_SCANS[_loudness_cache_key(self._URL)].cancel()
            assert await caller is None

        process.kill.assert_called_once()

    async def test_no_more_than_two_scans_run_at_once(self) -> None:
        """A long scan keeps about two cores busy; eight at once saturated a
        twelve-core host and every one of them missed its bound."""
        assert youtube._SCAN_CONCURRENCY == 2
        process, spawn = self._child(stderr=_SUMMARY, hangs=True)
        release = process.ended
        with patch("asyncio.create_subprocess_exec", new=spawn):
            songs = [
                asyncio.ensure_future(
                    measure_loudness(
                        "https://cdn/a", f"{self._URL}{n}", None, duration=240
                    )
                )
                for n in range(3)
            ]
            await settle()
            assert len(process.spawns) == 2
            release.set()
            results = await asyncio.gather(*songs)

        assert len(process.spawns) == 3
        assert all(r == Loudness(i=-19.7, peak=-3.8) for r in results)

    def test_the_bound_is_rebuilt_for_a_new_loop(self) -> None:
        """A Semaphore binds to the first loop that waits on it, and the bot's loop
        is not the first one a process (or a test run) creates."""

        async def grab() -> asyncio.Semaphore:
            return youtube._scan_slot()

        first, second = asyncio.run(grab()), asyncio.run(grab())
        assert first is not second

    async def test_a_cancelled_scan_gives_its_slot_back(self) -> None:
        process, spawn = self._child(hangs=True)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            for n in range(youtube._SCAN_CONCURRENCY):
                asyncio.ensure_future(
                    measure_loudness("https://cdn/a", f"{self._URL}{n}", None)
                )
            await settle()
            for job in list(youtube._INFLIGHT_SCANS.values()):
                job.cancel()
            await settle()
            assert not youtube._scan_slot().locked()

        assert len(process.spawns) == youtube._SCAN_CONCURRENCY

    @staticmethod
    def _printed(covered: str) -> bytes:
        """A summary and the closing progress line that says how much was read."""
        return (
            TestEbur128Summary._CAPTURED + f"size=N/A time={covered} bitrate=N/A\n"
        ).encode()

    async def test_a_scan_reads_at_most_twenty_minutes(self) -> None:
        """Measured on nine 43-150 minute recordings, a 20-minute prefix landed
        within 1.1 LU of the whole; reading more is bytes and CPU for nothing."""
        assert youtube._SCAN_MAX_AUDIO_SECS == 1200.0
        process, spawn = self._child(stderr=self._printed("00:04:00.00"))

        with patch("asyncio.create_subprocess_exec", new=spawn):
            await measure_loudness("https://cdn/a", self._URL, None, duration=240)

        argv = process.argv
        assert argv[argv.index("-t") + 1] == "1200"
        assert argv.index("-t") < argv.index("-i")

    async def test_a_song_within_the_cap_is_a_whole_reading(
        self, fake_redis: Any
    ) -> None:
        _, spawn = self._child(stderr=self._printed("00:04:00.00"))
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness(
                "https://cdn/a", self._URL, fake_redis, duration=240
            )

        assert measured == Loudness(i=-19.7, peak=-3.8)
        stored = json.loads(await fake_redis.get(_loudness_cache_key(self._URL)))
        assert stored == {"i": -19.7, "peak": -3.8}

    async def test_a_long_song_is_cached_as_its_prefix_for_a_month(
        self, fake_redis: Any
    ) -> None:
        """Every re-scan would read the same twenty minutes, so the prefix is the
        song's level, not a reading to retry."""
        _, spawn = self._child(stderr=self._printed("00:20:00.02"))
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness(
                "https://cdn/a", self._URL, fake_redis, duration=5400
            )

        assert measured == Loudness(i=-19.7, peak=-3.8, covered_secs=1200.02)
        key = _loudness_cache_key(self._URL)
        assert json.loads(await fake_redis.get(key)) == {
            "i": -19.7,
            "peak": -3.8,
            "covered": 1200.02,
        }
        assert await fake_redis.ttl(key) > youtube._LOUDNESS_UNMEASURED_TTL

    async def test_a_cached_prefix_reads_back_with_its_coverage(
        self, fake_redis: Any
    ) -> None:
        await cache_set(
            fake_redis,
            _loudness_cache_key(self._URL),
            {"i": -12.5, "peak": -1.2, "covered": 1200.0},
            60,
        )
        assert await measure_loudness(
            "https://cdn/a", self._URL, fake_redis
        ) == Loudness(i=-12.5, peak=-1.2, covered_secs=1200.0)

    async def test_a_scan_stopped_at_its_deadline_keeps_ten_minutes_for_an_hour(
        self, fake_redis: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A slow fetch: SIGINT makes ffmpeg print the summary of what it read.
        Ten minutes of a long recording landed within 2.5 LU of the whole, against
        up to 9.8 off target unmeasured — but a faster fetch would read more, so
        it is retried within the hour."""
        assert youtube._PARTIAL_MIN_SECS == 600.0
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        process, spawn = self._child(hangs=True, on_stop=self._printed("00:12:00.00"))
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness(
                "https://cdn/a", self._URL, fake_redis, duration=5400
            )

        assert measured == Loudness(i=-19.7, peak=-3.8, covered_secs=720.0)
        process.send_signal.assert_called_once_with(signal.SIGINT)
        process.kill.assert_not_called()
        key = _loudness_cache_key(self._URL)
        assert json.loads(await fake_redis.get(key))["covered"] == 720.0
        assert await fake_redis.ttl(key) == youtube._LOUDNESS_UNMEASURED_TTL

    async def test_a_fetch_blocked_on_the_network_takes_a_second_signal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ffmpeg reads the first SIGINT between packets, and one stalled inside a
        read never gets there; the ffmpeg tier measures it on the real binary."""
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        process, spawn = self._child(
            hangs=True, on_stop=self._printed("00:12:00.00"), signals_to_stop=2
        )
        with patch("asyncio.create_subprocess_exec", new=spawn):
            measured = await measure_loudness(
                "https://cdn/a", self._URL, None, duration=5400
            )

        assert measured is not None and measured.covered_secs == 720.0
        assert process.send_signal.call_count == 2
        process.kill.assert_not_called()

    async def test_a_source_ffmpeg_finds_endless_is_stopped_before_its_audio(
        self, fake_redis: Any
    ) -> None:
        """No duration from yt-dlp: the header decides, and `Duration: N/A` is a
        radio stream the scan would otherwise read for its whole deadline."""
        process, spawn = self._child(
            stderr=b"Input #0, mp3\n  Duration: N/A, start: 0.000000\n", hangs=True
        )
        with patch("asyncio.create_subprocess_exec", new=spawn):
            assert (
                await asyncio.wait_for(
                    measure_loudness("https://cdn/a", self._URL, fake_redis), 1
                )
                is None
            )

        process.kill.assert_called_once()
        assert json.loads(await fake_redis.get(_loudness_cache_key(self._URL))) == {
            "unmeasured": True
        }

    async def test_a_song_with_a_known_duration_is_not_held_to_the_header(
        self,
    ) -> None:
        """The check costs nothing, but a source yt-dlp gave a duration has
        already said it ends."""
        _, spawn = self._child(stderr=b"  Duration: N/A\n" + _SUMMARY)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            assert await measure_loudness(
                "https://cdn/a", self._URL, None, duration=240
            ) == Loudness(i=-19.7, peak=-3.8)

    @pytest.mark.parametrize("covered", ["00:09:59.00", None])
    async def test_a_stopped_scan_short_of_ten_minutes_is_not_a_level(
        self,
        fake_redis: Any,
        monkeypatch: pytest.MonkeyPatch,
        covered: Optional[str],
    ) -> None:
        """Five minutes of a long recording sat up to 2.9 LU off the whole, and a
        reading that does not say how much it covered covers nothing provable."""
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        printed = self._printed(covered) if covered else _SUMMARY
        _, spawn = self._child(hangs=True, on_stop=printed)
        with patch("asyncio.create_subprocess_exec", new=spawn):
            assert (
                await measure_loudness(
                    "https://cdn/a", self._URL, fake_redis, duration=5400
                )
                is None
            )

        key = _loudness_cache_key(self._URL)
        assert json.loads(await fake_redis.get(key)) == {"unmeasured": True}

    async def test_a_scan_that_printed_no_summary_is_not_a_level(self) -> None:
        _, spawn = self._child(stderr=b"ffmpeg: Server returned 403 Forbidden\n")
        with patch("asyncio.create_subprocess_exec", new=spawn):
            assert await measure_loudness("https://cdn/a", self._URL, None) is None

    async def test_the_scan_suppresses_the_progress_line(self) -> None:
        """ffmpeg's progress line is carriage-returned, and the summary pattern is
        anchored per line. `-nostats` is what keeps the two from meeting."""
        process, spawn = self._child(stderr=_SUMMARY)

        with patch("asyncio.create_subprocess_exec", new=spawn):
            await measure_loudness("https://cdn/a", self._URL, None)

        assert "-nostats" in process.argv
        assert "-reconnect_on_http_error" in process.argv

    async def test_the_scan_reads_sample_peak(self) -> None:
        """Sample peak is the one alimiter holds the ceiling on, and asking for it
        costs what asking for no peak costs — `peak=true` is four times the scan."""
        process, spawn = self._child(stderr=_SUMMARY)

        with patch("asyncio.create_subprocess_exec", new=spawn):
            await measure_loudness("https://cdn/a", self._URL, None)

        assert "ebur128=framelog=quiet:peak=sample" in process.argv

    @pytest.mark.parametrize(
        ("kind", "kwargs"),
        [("no summary", {"stderr": b"nothing useful\n"}), ("timeout", {"hangs": True})],
    )
    async def test_a_scan_that_measured_nothing_is_remembered_briefly(
        self, fake_redis: Any, kind: str, kwargs: dict[str, Any]
    ) -> None:
        """Otherwise the whole timeout is spent again on every play of a song the
        knob cannot cover, and it never yields a level."""
        _, spawn = self._child(**kwargs)
        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch.object(youtube, "_SCAN_DEADLINE_SECS", 0.01),
            patch.object(youtube, "_SCAN_STOP_GRACE_SECS", 0.01),
        ):
            assert (
                await measure_loudness("https://cdn/a", self._URL, fake_redis) is None
            )

        key = _loudness_cache_key(self._URL)
        assert json.loads(await fake_redis.get(key)) == {"unmeasured": True}
        assert await fake_redis.ttl(key) == youtube._LOUDNESS_UNMEASURED_TTL

    async def test_a_remembered_failure_spawns_nothing(self, fake_redis: Any) -> None:
        await cache_set(
            fake_redis, _loudness_cache_key(self._URL), {"unmeasured": True}, 60
        )

        refuse = _refusing("re-scanned a song that already measured nothing")

        with patch("asyncio.create_subprocess_exec", new=refuse):
            assert (
                await measure_loudness("https://cdn/a", self._URL, fake_redis) is None
            )

    async def test_a_missing_ffmpeg_is_not_a_failed_play(self) -> None:
        """A level is an improvement to a play, not a precondition for one."""

        async def missing(*_args: Any, **_kwargs: Any) -> Any:
            raise FileNotFoundError(2, "No such file or directory: 'ffmpeg'")

        with patch("asyncio.create_subprocess_exec", new=missing):
            assert await measure_loudness("https://cdn/a", self._URL, None) is None


class TestScanCoveredSecs:
    """How much audio a scan read, which decides whether a cut-short one counts."""

    def test_the_closing_line_is_read(self) -> None:
        assert (
            youtube._scan_covered_secs("size=N/A time=01:02:03.50 bitrate=N/A")
            == 3723.5
        )

    def test_the_last_line_wins(self) -> None:
        printed = "time=00:00:01.00\nsize=N/A time=00:20:00.00 bitrate=N/A\n"
        assert youtube._scan_covered_secs(printed) == 1200.0

    def test_nothing_printed_is_nothing_known(self) -> None:
        assert youtube._scan_covered_secs("I: -14.0 LUFS") is None


def _googlevideo(clen: object, host: str = "rr1---sn-abc.googlevideo.com") -> str:
    return f"https://{host}/videoplayback?expire=1&itag=251&clen={clen}&sig=SECRET"


class _RangeServer:
    """What `_feed_ranges` sees of a session: `get()` answering each request from a
    script, and the Range header every request carried. A script entry is a status,
    or `("dies", n)` for a 206 whose connection dies n bytes in."""

    def __init__(self, payload: bytes, script: Optional[list[Any]] = None) -> None:
        self.payload = payload
        self.script = list(script or [])
        self.asked: list[tuple[int, int]] = []

    def get(self, _url: object, *, headers: dict[str, str], **_kwargs: Any) -> Any:
        first, last = (
            int(n) for n in headers["Range"].removeprefix("bytes=").split("-")
        )
        self.asked.append((first, last))
        step = self.script.pop(0) if self.script else 206
        body = self.payload[first : last + 1]

        async def chunks() -> Any:
            if step == 206:
                # Two chunks, so a cursor that counts requests rather than bytes
                # shows up as a wrong Range.
                yield body[: len(body) // 2]
                yield body[len(body) // 2 :]
                return
            yield body[: step[1]]
            raise aiohttp.ClientPayloadError("connection died")

        response = MagicMock()
        response.status = step if isinstance(step, int) else 206
        response.content.iter_any = chunks
        entered = MagicMock()
        entered.__aenter__ = AsyncMock(return_value=response)
        entered.__aexit__ = AsyncMock(return_value=False)
        return entered


class _Stdin:
    """The scan's stdin: what was written to it, and whether it was closed."""

    def __init__(self, on_close: Optional[Callable[[], None]] = None) -> None:
        self.written = bytearray()
        self.closed = False
        self.on_close = on_close

    def write(self, data: bytes) -> None:
        assert not self.closed
        self.written += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        if self.on_close is not None:
            self.on_close()


class TestRangedScanSize:
    @pytest.mark.parametrize(
        "url",
        [
            # Another host's `clen` says nothing about how it serves a range.
            "https://cdn.example.com/a.webm?clen=99999999",
            "https://googlevideo.com.example.net/videoplayback?clen=99999999",
            "https://notgooglevideo.com/videoplayback?clen=99999999",
            # The muxed rung's HLS manifest: a path, and no size.
            "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/x.m3u8",
            "https://rr1---sn-abc.googlevideo.com/videoplayback?itag=251",
            "https://rr1---sn-abc.googlevideo.com/videoplayback?clen=lots",
            "not a url",
        ],
    )
    def test_only_a_sized_googlevideo_file_has_one(self, url: str) -> None:
        assert youtube._ranged_scan_size(url) is None

    def test_it_is_the_clen(self) -> None:
        assert youtube._ranged_scan_size(_googlevideo(16_216_875)) == 16_216_875


class TestFeedRanges:
    """googlevideo serves one request for more than 10 MB at about twice realtime,
    which no scan timeout covers; asked for in ranges of that size it is served at
    full speed. See docs/ARCHITECTURE.md#loudness-normalization."""

    _RANGE = 1000
    _URL = _googlevideo(0)

    @pytest.fixture(autouse=True)
    def _small_ranges(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(youtube, "_SCAN_RANGE_BYTES", self._RANGE)

    async def _feed(self, server: _RangeServer) -> _Stdin:
        stdin = _Stdin()
        with patch("src.youtube._get_probe_session", return_value=server):
            try:
                await youtube._feed_ranges(
                    self._URL, len(server.payload), cast(Any, stdin)
                )
            finally:
                self.stdin = stdin
        return stdin

    @pytest.mark.parametrize("size", [1, 999, 1000, 1001, 2000, 2005, 6437])
    async def test_the_ranges_cover_every_byte_once(self, size: int) -> None:
        payload = bytes(n % 251 for n in range(size))
        server = _RangeServer(payload)

        stdin = await self._feed(server)

        assert bytes(stdin.written) == payload
        assert stdin.closed
        assert server.asked[0][0] == 0
        assert server.asked[-1][1] == size - 1
        for (_, last), (first, _) in zip(server.asked, server.asked[1:]):
            assert first == last + 1
        assert all(last - first < self._RANGE for first, last in server.asked)

    async def test_a_dead_connection_resumes_at_the_byte_it_reached(self) -> None:
        payload = bytes(n % 251 for n in range(2500))
        # The second range delivers 300 of its 1000 bytes and dies.
        server = _RangeServer(payload, [206, ("dies", 300)])

        stdin = await self._feed(server)

        assert bytes(stdin.written) == payload
        assert server.asked == [(0, 999), (1000, 1999), (1300, 2299), (2300, 2499)]

    async def test_a_5xx_is_retried(self) -> None:
        payload = bytes(1500)
        server = _RangeServer(payload, [503, 206, 503])

        stdin = await self._feed(server)

        assert bytes(stdin.written) == payload
        assert server.asked == [(0, 999), (0, 999), (1000, 1499), (1000, 1499)]

    async def test_it_gives_up_after_the_retries(self) -> None:
        server = _RangeServer(bytes(5000), [("dies", 0)] * 50)

        with pytest.raises(aiohttp.ClientPayloadError):
            await self._feed(server)

        assert len(server.asked) == youtube._SCAN_FETCH_RETRIES + 1
        assert self.stdin.closed

    @pytest.mark.parametrize("status", [403, 404, 429, 200])
    async def test_any_other_answer_ends_the_scan_at_once(self, status: int) -> None:
        """A 403 is a revoked URL and asking again does not un-revoke it. A 200 is
        a server that ignored the Range and sent the whole file from byte 0."""
        server = _RangeServer(bytes(5000), [206, status])

        with pytest.raises(aiohttp.ClientResponseError) as raised:
            await self._feed(server)

        assert raised.value.status == status
        assert len(server.asked) == 2
        assert self.stdin.closed
        assert len(self.stdin.written) == self._RANGE


class TestMeasureLoudnessInRanges:
    """The half of a ranged scan that is measure_loudness's: which songs take it,
    what ffmpeg is asked to read, and what a failed feed costs."""

    _PAGE = "https://yt.com/watch?v=long"
    _LONG = _googlevideo(youtube._SCAN_RANGE_BYTES + 1)

    @staticmethod
    def _child(
        *, hangs: bool = False, printed: bytes = _SUMMARY
    ) -> tuple[_ScanChild, Callable[..., Awaitable[Any]]]:
        """The ffmpeg child of a ranged scan, which finishes when its stdin closes,
        and the create_subprocess_exec that answers with it."""
        process = _ScanChild(printed, hangs=hangs, piped=True)
        return process, process.spawner()

    @staticmethod
    def _feeds(payload: bytes = b"audio") -> Any:
        async def feed(_url: str, _size: int, stdin: _Stdin) -> None:
            stdin.write(payload)
            stdin.close()

        return feed

    async def test_a_song_over_the_range_is_piped_in(self, fake_redis: Any) -> None:
        process, spawn = self._child()
        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=self._feeds(b"the song")),
        ):
            measured = await measure_loudness(self._LONG, self._PAGE, fake_redis)

        argv, kwargs = process.spawns[0]
        assert measured == Loudness(i=-19.7, peak=-3.8)
        assert argv[argv.index("-i") + 1] == "pipe:0"
        assert self._LONG not in argv
        assert kwargs["stdin"] == asyncio.subprocess.PIPE
        assert bytes(process.stdin.written) == b"the song"
        process.kill.assert_not_called()

    @pytest.mark.parametrize(
        "url",
        [
            _googlevideo(youtube._SCAN_RANGE_BYTES),
            _googlevideo(1),
            "https://cdn.example.com/a.webm?clen=99999999",
        ],
    )
    async def test_any_other_song_is_ffmpegs_own_request(self, url: str) -> None:
        process, spawn = TestMeasureLoudness._child(stderr=_SUMMARY)
        refuse = _refusing("fetched a song ffmpeg reads at full speed itself")

        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=refuse),
        ):
            assert await measure_loudness(url, self._PAGE, None) is not None

        argv, kwargs = process.spawns[0]
        assert argv[argv.index("-i") + 1] == url
        assert "-reconnect_on_http_error" in argv
        assert kwargs["stdin"] is None

    @pytest.mark.parametrize(
        "error",
        [
            aiohttp.ClientResponseError(
                aiohttp.RequestInfo(
                    URL(_googlevideo(1)), "GET", cast(Any, {}), URL(_googlevideo(1))
                ),
                (),
                status=403,
            ),
            aiohttp.ClientPayloadError("connection died"),
            youtube.ProbeSessionClosed("closed"),
            BrokenPipeError(32, "Broken pipe"),
        ],
        ids=["refused", "dead", "shutdown", "ffmpeg-gone"],
    )
    async def test_a_feed_that_failed_is_not_a_level(
        self, fake_redis: Any, error: Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        """ffmpeg still prints a summary, of the audio that reached it."""
        process, spawn = self._child()

        async def feed(_url: str, _size: int, stdin: _Stdin) -> None:
            stdin.write(b"half a song")
            stdin.close()
            raise error

        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=feed),
            caplog.at_level(logging.WARNING),
        ):
            assert await measure_loudness(self._LONG, self._PAGE, fake_redis) is None

        key = _loudness_cache_key(self._PAGE)
        assert json.loads(await fake_redis.get(key)) == {"unmeasured": True}
        process.kill.assert_called_once()
        assert "SECRET" not in caplog.text

    async def test_a_failed_feed_does_not_leave_the_reader_running(self) -> None:
        """The child is killed after the scan gives up, and a reader still waiting
        on its stderr then would be a task nothing holds."""
        process, spawn = self._child(hangs=True)

        async def feed(*_args: Any) -> None:
            raise aiohttp.ClientPayloadError("connection died")

        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=feed),
        ):
            assert await measure_loudness(self._LONG, self._PAGE, None) is None

        process.kill.assert_called_once()
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    async def test_a_long_song_is_fed_only_its_first_twenty_minutes(self) -> None:
        """The serves are near-constant bitrate, so the same share of the bytes is
        the same share of the song — and `-t` would end ffmpeg mid-feed, which the
        feed would read as a broken pipe."""
        process, spawn = self._child()
        fed: list[int] = []

        async def feed(_url: str, size: int, stdin: _Stdin) -> None:
            fed.append(size)
            stdin.close()

        size = youtube._SCAN_RANGE_BYTES + 1
        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=feed),
        ):
            await measure_loudness(self._LONG, self._PAGE, None, duration=3600)
            await measure_loudness(self._LONG, f"{self._PAGE}2", None, duration=1200)

        assert fed == [math.ceil(size / 3), size]
        assert all("-t" not in argv for argv, _ in process.spawns)

    async def test_a_deadline_ends_the_feed_rather_than_signalling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Closing stdin is ffmpeg's end of input, and it prints its summary of
        what reached it; a SIGINT racing that close is not needed."""
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        process, spawn = self._child(
            printed=TestMeasureLoudness._printed("00:15:00.00")
        )

        async def feed(_url: str, _size: int, stdin: _Stdin) -> None:
            try:
                stdin.write(b"some")
                await asyncio.Event().wait()
            finally:
                stdin.close()

        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=feed),
        ):
            measured = await measure_loudness(
                self._LONG, self._PAGE, None, duration=3600
            )

        assert measured == Loudness(i=-19.7, peak=-3.8, covered_secs=900.0)
        process.send_signal.assert_not_called()
        assert process.stdin.closed

    async def test_a_feed_that_times_out_on_its_own_is_a_failure(self) -> None:
        """aiohttp's own timeouts are TimeoutErrors too, and only the scan's
        deadline means "stop and keep what was read"."""
        process, spawn = self._child(
            printed=TestMeasureLoudness._printed("00:15:00.00")
        )

        async def feed(_url: str, _size: int, stdin: _Stdin) -> None:
            stdin.close()
            raise aiohttp.ServerTimeoutError("read timed out")

        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=feed),
        ):
            assert (
                await measure_loudness(self._LONG, self._PAGE, None, duration=3600)
                is None
            )

        process.send_signal.assert_not_called()

    async def test_a_child_that_never_finishes_is_killed_and_not_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(youtube, "_SCAN_DEADLINE_SECS", 0.01)
        monkeypatch.setattr(youtube, "_SCAN_STOP_GRACE_SECS", 0.01)
        process, spawn = self._child(hangs=True)
        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=self._feeds()),
        ):
            measured = await asyncio.wait_for(
                measure_loudness(self._LONG, self._PAGE, None), 5
            )

        assert measured is None
        process.kill.assert_called_once()
        await settle()
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    async def test_a_scan_cancelled_at_shutdown_kills_its_child_and_feed(self) -> None:
        process, spawn = self._child(hangs=True)
        with (
            patch("asyncio.create_subprocess_exec", new=spawn),
            patch("src.youtube._feed_ranges", new=self._feeds()),
        ):
            task = asyncio.ensure_future(measure_loudness(self._LONG, self._PAGE, None))
            await settle(5)
            youtube._INFLIGHT_SCANS[_loudness_cache_key(self._PAGE)].cancel()
            assert await task is None

        process.kill.assert_called_once()
        await settle()
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


class TestYtStreamLoudness:
    """What the mode does to one song's argv, end to end."""

    async def test_off_still_copies_the_bitstream(self) -> None:
        codec, options = await _stream_args(loudness=LoudnessMode.OFF)
        assert codec == "copy"
        assert "-filter:a" not in options

    async def test_peak_re_encodes_with_the_limiter(self) -> None:
        codec, options = await _stream_args(loudness=LoudnessMode.PEAK)
        assert codec is None
        assert f"-filter:a {_PEAK_LIMITER}" in options

    async def test_peak_measures_nothing(self) -> None:
        """The ceiling needs no measurement, and that is the only reason PEAK adds
        no wait to a first play. A gate that let it scan would cost every one."""

        refuse = _refusing("scanned a song for a mode that needs no level")

        codec, options = await _stream_args(loudness=LoudnessMode.PEAK, spawn=refuse)
        assert codec is None
        assert "volume=" not in options

    async def test_normalize_measures_the_song_and_emits_its_gain(self) -> None:
        codec, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE,
            stderr=_SUMMARY,
        )
        assert codec is None
        # -19.7 LUFS against a -14 target.
        assert "volume=5.7dB" in options
        assert options.index("volume=5.7dB") < options.index("alimiter")

    async def test_normalize_plays_a_song_it_could_not_measure(self) -> None:
        codec, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, stderr=b"nope"
        )
        assert codec is None
        assert "volume=" not in options
        assert _PEAK_LIMITER in options

    @pytest.mark.parametrize(
        "flags",
        [{"is_live": True}, {"live_status": "is_live"}, {"live_status": "post_live"}],
    )
    async def test_a_livestream_is_never_scanned(self, flags: dict[str, Any]) -> None:
        """The scan would read the stream until its deadline and measure whatever
        it happened to catch."""

        refuse = _refusing("scanned a livestream")

        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, duration=None, spawn=refuse, **flags
        )

        assert _PEAK_LIMITER in options

    async def test_a_direct_file_with_no_duration_is_measured(self) -> None:
        """yt-dlp's generic extractor reports no duration for a direct MP3, and
        once was the reason normalize never moved one."""
        printed = (
            b"  Duration: 00:06:12.72, start: 0.000000, bitrate: 192 kb/s\n" + _SUMMARY
        )
        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, duration=None, stderr=printed
        )

        assert "volume=5.7dB" in options

    async def test_an_endless_source_yt_dlp_did_not_flag_is_refused_at_once(
        self,
    ) -> None:
        """An Icecast stream looks like a direct file to yt-dlp. ffmpeg says
        `Duration: N/A` before it reads any audio, and the scan stops there."""
        process, spawn = TestMeasureLoudness._child(
            stderr=b"  Duration: N/A, start: 0.000000, bitrate: 128 kb/s\n",
            hangs=True,
        )
        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, duration=None, spawn=spawn
        )

        assert "volume=" not in options
        process.kill.assert_called_once()

    async def test_a_play_waits_for_the_scan_at_most_the_knob(self) -> None:
        """The knob is the silence a listener sits through, so it bounds the wait
        and not the scan, which goes on to cache what it measures."""
        config.loudness_scan_timeout_secs.set_override(3.0)
        asked: dict[str, Any] = {}

        async def measure(*_args: Any, **kwargs: Any) -> None:
            asked.update(kwargs)

        with patch("src.youtube.measure_loudness", new=measure):
            await _stream_args(loudness=LoudnessMode.NORMALIZE, duration=213)

        assert asked == {"duration": 213, "wait": 3.0}

    _no_scan = staticmethod(_refusing("scanned a song YouTube had already measured"))

    async def test_youtubes_own_figure_is_the_gain_and_nothing_is_scanned(
        self,
    ) -> None:
        """The player response yt-dlp already fetched carries the loudness YouTube
        normalizes against — within 0.05 dB of ebur128 on every song measured — so
        a normalizing server's first play of a song waits for nothing."""
        codec, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, spawn=self._no_scan, loudness_lkfs=-8.29
        )

        assert codec is None
        # -8.29 LUFS against a -14 target.
        assert "volume=-5.7dB" in options
        assert options.index("volume=-5.7dB") < options.index("alimiter")

    async def test_a_livestream_with_a_figure_is_normalized(self) -> None:
        """Being live only rules out the scan."""
        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE,
            duration=None,
            spawn=self._no_scan,
            loudness_lkfs=-20.0,
            is_live=True,
        )
        assert "volume=6.0dB" in options

    @pytest.mark.parametrize(
        "figure", [None, "-8.29", True, float("nan"), float("inf"), [-8.29]]
    )
    async def test_a_figure_that_is_not_a_number_falls_to_the_scan(
        self, figure: Any
    ) -> None:
        """It has been through the stream cache, and a NaN would be the gain."""
        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE,
            stderr=_SUMMARY,
            loudness_lkfs=figure,
        )
        assert "volume=5.7dB" in options

    @pytest.mark.parametrize("mode", [LoudnessMode.OFF, LoudnessMode.PEAK])
    async def test_only_normalize_reads_the_figure(self, mode: LoudnessMode) -> None:
        _, options = await _stream_args(loudness=mode, loudness_lkfs=-8.29)
        assert "volume=" not in options

    async def test_the_figure_is_clamped_like_a_measured_one(self) -> None:
        _, options = await _stream_args(
            loudness=LoudnessMode.NORMALIZE, spawn=self._no_scan, loudness_lkfs=-60.0
        )
        assert "volume=12.0dB" in options

    def test_the_span_says_where_the_level_came_from(self) -> None:
        """`youtube` against `scan` is how an operator sees the capture stop working
        after a yt-dlp bump: the songs still normalize, and every one waits."""
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        with provider.get_tracer("t").start_as_current_span("song"):
            lufs = youtube._player_loudness(
                cast(Any, _fake_ytdl_data(loudness_lkfs=-8.29))
            )

        assert lufs == -8.29
        attributes = exporter.get_finished_spans()[-1].attributes or {}
        assert attributes["ytdl.loudness_source"] == "youtube"
        assert attributes["ytdl.loudness_lufs"] == -8.29

    def test_a_cache_hit_carries_the_figure(self) -> None:
        """Otherwise every cached play of a YouTube song falls back to the scan."""
        assert "loudness_lkfs" in _STREAM_CACHE_FIELDS


class TestScanTarget:
    """Which URL a scan reads. A YouTube song only reaches the scan without its own
    figure — a moved capture seam, a non-default track, a `-drc` serve — and then
    its itag 249 measures what 251 does at a third of the bytes."""

    @staticmethod
    def _data(format_id: str, **extra: Any) -> Any:
        return {
            "url": "https://cdn/served",
            "format_id": format_id,
            "duration": 200,
            **extra,
        }

    def test_the_lifted_249_is_scanned(self) -> None:
        """The ladder keeps three rungs, 251-140-250 on a typical video, so the 249
        a scan wants is lifted on its own in the worker."""
        data = self._data("251", scan_url="https://cdn/lifted-249")
        assert youtube._scan_target(data) == "https://cdn/lifted-249"

    @pytest.mark.parametrize(
        ("format_id", "extra"),
        [
            ("251", {}),
            # A different encode of the very thing measured.
            ("251-drc", {"scan_url": "https://cdn/lifted-249"}),
            ("hls_aac_160k", {"scan_url": "https://cdn/lifted-249"}),
        ],
    )
    def test_anything_else_scans_what_plays(
        self, format_id: str, extra: dict[str, str]
    ) -> None:
        assert youtube._scan_target(self._data(format_id, **extra)) == (
            "https://cdn/served"
        )

    def test_the_lifted_url_survives_the_stream_cache(self) -> None:
        assert "scan_url" in youtube._STREAM_CACHE_FIELDS

    def test_a_livestream_has_no_target(self) -> None:
        data = self._data("251", scan_url="https://cdn/249", is_live=True)
        assert youtube._scan_target(data) is None

    async def test_a_play_scans_the_249(self) -> None:
        process, spawn = TestMeasureLoudness._child(stderr=_SUMMARY)

        await _stream_args(
            loudness=LoudnessMode.NORMALIZE,
            spawn=spawn,
            scan_url="https://cdn/249",
        )

        argv = process.argv
        assert argv[argv.index("-i") + 1] == "https://cdn/249"


class TestLiftScanUrl:
    """The worker keeps the served track's 249 before `formats` is dropped."""

    @staticmethod
    def _node(format_id: str, *ids: str) -> dict[str, Any]:
        return {
            "format_id": format_id,
            "formats": [{"format_id": f, "url": f"https://cdn/{f}"} for f in ids],
        }

    @pytest.mark.parametrize(
        ("served", "ids", "lifted"),
        [
            ("251", ("249", "250", "140", "251"), "https://cdn/249"),
            ("251-23", ("249-0", "249-23", "251-23"), "https://cdn/249-23"),
            ("140", ("249", "140"), "https://cdn/249"),
            ("251", ("250", "140", "251"), None),
            ("249", ("249",), None),
            ("251-drc", ("249", "249-drc"), None),
            ("hls_aac_160k", ("249",), None),
        ],
    )
    def test_which_url_is_lifted(
        self, served: str, ids: tuple[str, ...], lifted: Optional[str]
    ) -> None:
        node = self._node(served, *ids)
        youtube._lift_scan_url(node)
        assert node.get("scan_url") == lifted

    def test_a_song_with_youtubes_figure_is_not_lifted(self) -> None:
        """It is never scanned, so its 1.2 KB of signed URL would be dead weight."""
        node = {**self._node("251", "249", "251"), "loudness_lkfs": -9.5}
        youtube._lift_scan_url(node)
        assert "scan_url" not in node

    def test_a_249_without_a_url_is_not_lifted(self) -> None:
        node = {"format_id": "251", "formats": [{"format_id": "249"}]}
        youtube._lift_scan_url(node)
        assert "scan_url" not in node

    def test_slimming_keeps_it_after_formats_leave(self) -> None:
        info = {
            "id": "x",
            "url": "https://cdn/251",
            "format_id": "251",
            "formats": [
                {"format_id": "249", "url": "https://cdn/249", "acodec": "opus"},
                {"format_id": "251", "url": "https://cdn/251", "acodec": "opus"},
            ],
        }
        slim = cast(Any, youtube._slim_info(info))
        assert slim["scan_url"] == "https://cdn/249"
        assert "formats" not in slim


class TestWarmStreamHandsTheScanItsStream:
    """What the enqueue warm hands a loudness scan: the stream it resolved, which
    the stream cache does not hold for every source."""

    _PAGE = "https://yt.com/v=warm"

    @staticmethod
    def _qobj() -> QueueObject:
        return QueueObject(
            webpage_url="https://yt.com/v=warm", title="W", requester=MagicMock()
        )

    async def test_a_cache_hit_hands_over_the_cached_entry(
        self, fake_redis: Redis
    ) -> None:
        cached = _fake_ytdl_data(webpage_url=self._PAGE)
        await fake_redis.set(f"ytdl:stream:{self._PAGE}", wire.dumps(cached))
        _, stream = await YTDL.warm_stream(self._qobj(), redis=fake_redis)
        assert stream is not None and stream["url"] == cached["url"]

    async def test_a_fresh_extraction_hands_over_what_it_cached(
        self, fake_redis: Redis
    ) -> None:
        data = _fake_ytdl_data(webpage_url=self._PAGE)
        with patch("src.youtube._ytdlp_extract", return_value=data):
            _, stream = await YTDL.warm_stream(self._qobj(), redis=fake_redis)
        assert stream is not None and stream["url"] == data["url"]
        assert await fake_redis.get(f"ytdl:stream:{self._PAGE}")

    async def test_a_url_never_cached_is_handed_over_all_the_same(
        self, fake_redis: Redis
    ) -> None:
        """SoundCloud's URLs carry no `expire`, so the warm neither probes nor
        caches them, and a scan reading the cache would find nothing to measure."""
        data = _fake_ytdl_data(
            webpage_url=self._PAGE, url="https://cf-hls-media.sndcdn.com/a.m3u8"
        )
        probe = AsyncMock()
        with (
            patch("src.youtube._ytdlp_extract", return_value=data),
            patch("src.youtube._probe_stream_url", new=probe),
        ):
            _, stream = await YTDL.warm_stream(self._qobj(), redis=fake_redis)
        assert stream is not None and stream["url"] == data["url"]
        assert await fake_redis.get(f"ytdl:stream:{self._PAGE}") is None
        probe.assert_not_awaited()

    async def test_a_url_the_probe_found_dead_is_withheld(
        self, fake_redis: Redis
    ) -> None:
        """Scanning it would cache "unmeasured" for an hour on a URL the play
        replaces with a fresh one."""
        data = _fake_ytdl_data(webpage_url=self._PAGE)
        with (
            patch("src.youtube._ytdlp_extract", return_value=data),
            patch(
                "src.youtube._probe_stream_url",
                new=AsyncMock(return_value=StreamProbe.DEAD),
            ),
        ):
            warmed, stream = await YTDL.warm_stream(self._qobj(), redis=fake_redis)
        assert warmed is not None
        assert stream is None

    async def test_no_redis_hands_over_nothing(self) -> None:
        qobj = self._qobj()
        assert await YTDL.warm_stream(qobj, redis=None) == (qobj, None)


class TestPrefetchLoudness:
    """The warm half of a scan: which queued songs it measures, from what."""

    _PAGE = "https://sc.com/a/b"
    _STREAM: Any = {"url": "https://cdn/a", "webpage_url": _PAGE, "duration": 200}

    async def _measured(self, redis: Any, **fields: Any) -> list[tuple[Any, ...]]:
        calls: list[tuple[Any, ...]] = []

        async def measure(*args: Any, **kwargs: Any) -> None:
            calls.append((*args, kwargs))

        qo = QueueObject(webpage_url=self._PAGE, title="Song", requester=MagicMock())
        with patch("src.youtube.measure_loudness", new=measure):
            await YTDL.prefetch_loudness(
                qo, cast(Any, {**self._STREAM, **fields}), redis
            )
        return calls

    async def test_it_measures_the_stream_and_waits_for_all_of_it(
        self, fake_redis: Any
    ) -> None:
        assert await self._measured(fake_redis) == [
            ("https://cdn/a", self._PAGE, fake_redis, {"duration": 200, "wait": None})
        ]

    async def test_a_song_youtube_measured_is_not_scanned(
        self, fake_redis: Any
    ) -> None:
        assert await self._measured(fake_redis, loudness_lkfs=-9.0) == []

    async def test_a_livestream_is_not_scanned(self, fake_redis: Any) -> None:
        assert await self._measured(fake_redis, duration=None, is_live=True) == []

    async def test_a_direct_file_is_measured_behind_the_live_check(
        self, fake_redis: Any
    ) -> None:
        assert await self._measured(fake_redis, duration=None) == [
            ("https://cdn/a", self._PAGE, fake_redis, {"duration": None, "wait": None})
        ]

    def test_the_live_flags_survive_the_stream_cache(self) -> None:
        """A cache hit without them reaches the scan's header check, which costs a
        connection to the stream to learn what yt-dlp already said."""
        assert {"is_live", "live_status"} <= youtube._STREAM_CACHE_FIELDS

    async def test_no_redis_has_nowhere_to_leave_the_level(self) -> None:
        assert await self._measured(None) == []

    async def test_the_play_after_it_reads_the_level(self, fake_redis: Any) -> None:
        """End to end through the real measure: the warm's scan lands in Redis and
        the play spawns nothing."""
        _, spawn = TestMeasureLoudness._child(stderr=_SUMMARY)
        qo = QueueObject(webpage_url=self._PAGE, title="Song", requester=MagicMock())
        with patch("asyncio.create_subprocess_exec", new=spawn):
            await YTDL.prefetch_loudness(qo, self._STREAM, fake_redis)

        refuse = _refusing("the play scanned a song its warm had measured")

        with patch("asyncio.create_subprocess_exec", new=refuse):
            assert await measure_loudness(
                "https://cdn/a", self._PAGE, fake_redis, wait=1.0
            ) == Loudness(i=-19.7, peak=-3.8)


def _player_response(video_id: object, lkfs: object) -> dict[str, Any]:
    return {
        "videoDetails": {"videoId": video_id},
        "playerConfig": {"audioConfig": {"trackAbsoluteLoudnessLkfs": lkfs}},
    }


@pytest.fixture
def player_loudness() -> Iterator[dict[str, float]]:
    """The worker's per-extraction figures, empty before and after."""
    youtube._PLAYER_LOUDNESS.clear()
    yield youtube._PLAYER_LOUDNESS
    youtube._PLAYER_LOUDNESS.clear()


class TestNotePlayerLoudness:
    """What is read out of yt-dlp's player responses. Their shape is YouTube's and
    yt-dlp's to change, so nothing here may raise."""

    def test_each_video_gets_its_own_figure(
        self, player_loudness: dict[str, float]
    ) -> None:
        youtube._note_player_loudness(
            [
                _player_response("aaa", -13.01),
                _player_response("bbb", -8),
                # What -7.08 looks like after YouTube's float32.
                _player_response("ccc", -7.0799999),
            ]
        )
        assert player_loudness == {"aaa": -13.01, "bbb": -8.0, "ccc": -7.08}
        assert all(type(lkfs) is float for lkfs in player_loudness.values())

    def test_the_first_client_to_answer_wins(
        self, player_loudness: dict[str, float]
    ) -> None:
        youtube._note_player_loudness(
            [_player_response("aaa", -13.01), _player_response("aaa", -12.0)]
        )
        assert player_loudness == {"aaa": -13.01}

    @pytest.mark.parametrize(
        "responses",
        [
            None,
            "responses",
            ({"videoDetails": {"videoId": "aaa"}},),
            [None, 3, "pr", []],
            [{}],
            [{"videoDetails": {"videoId": "aaa"}}],
            [{"videoDetails": {"videoId": "aaa"}, "playerConfig": None}],
            [{"videoDetails": None, "playerConfig": {"audioConfig": {}}}],
            [_player_response("aaa", None)],
            [_player_response("aaa", "-13.01")],
            [_player_response("aaa", True)],
            [_player_response("aaa", float("nan"))],
            [_player_response("aaa", float("-inf"))],
            [_player_response(None, -13.01)],
            [_player_response(123, -13.01)],
        ],
    )
    def test_anything_else_is_ignored_without_raising(
        self, player_loudness: dict[str, float], responses: Any
    ) -> None:
        youtube._note_player_loudness(responses)
        assert player_loudness == {}

    def test_one_bad_response_does_not_cost_the_next(
        self, player_loudness: dict[str, float]
    ) -> None:
        youtube._note_player_loudness([{}, None, _player_response("bbb", -9.5)])
        assert player_loudness == {"bbb": -9.5}


class TestCapturePlayerLoudness:
    """The seam is a private method of the pinned yt-dlp. A bump that moves it must
    fail here, not turn every YouTube song's first play back into a scan in
    production with nothing to show for it."""

    @pytest.fixture(autouse=True)
    def _restore_the_extractor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from yt_dlp.extractor.youtube import YoutubeIE

        self.extractor = cast(Any, YoutubeIE)
        monkeypatch.setattr(
            YoutubeIE, "_extract_player_responses", YoutubeIE._extract_player_responses
        )
        monkeypatch.setattr(
            youtube, "_noting_player_loudness", youtube._noting_player_loudness
        )

    def test_the_pinned_yt_dlp_has_the_seam_and_its_shape(self) -> None:
        import inspect

        assert youtube.capture_player_loudness() is True
        installed = self.extractor._extract_player_responses
        assert installed is youtube._noting_player_loudness
        # What the wrapper reads: a tuple whose first item is the responses.
        source = inspect.getsource(inspect.unwrap(installed))
        assert "return prs, player_url" in source
        assert "prs.append(" in source

    def test_every_extraction_installs_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In the worker, where the extraction runs — the parent never imports the
        extractor at all."""
        import inspect

        bare = inspect.unwrap(self.extractor._extract_player_responses)
        monkeypatch.setattr(self.extractor, "_extract_player_responses", bare)
        monkeypatch.setattr(youtube, "_noting_player_loudness", None)

        with patch("src.youtube.youtube_dl.YoutubeDL") as ydl:
            ydl.return_value.extract_info.return_value = {"id": "aaa", "url": "u"}
            _ytdlp_extract(ExtractRequest(url="u", opts={}))

        installed = self.extractor._extract_player_responses
        assert installed is not bare
        assert installed is youtube._noting_player_loudness

    def test_a_second_call_does_not_wrap_the_wrapper(self) -> None:
        youtube.capture_player_loudness()
        once = self.extractor._extract_player_responses
        assert youtube.capture_player_loudness() is True
        assert self.extractor._extract_player_responses is once

    def test_the_result_passes_through_and_its_figures_are_noted(
        self, monkeypatch: pytest.MonkeyPatch, player_loudness: dict[str, float]
    ) -> None:
        result = ([_player_response("aaa", -13.01)], "https://player.js")
        seen: list[tuple[Any, ...]] = []

        def original(*args: Any, **kwargs: Any) -> Any:
            seen.append((args, kwargs))
            return result

        monkeypatch.setattr(self.extractor, "_extract_player_responses", original)
        assert youtube.capture_player_loudness() is True

        answered = self.extractor._extract_player_responses("ie", "clients", x=1)

        assert answered is result
        assert seen == [(("ie", "clients"), {"x": 1})]
        assert player_loudness == {"aaa": -13.01}

    @pytest.mark.parametrize("result", [None, (), [], "prs", ([],), (None, None)])
    def test_a_result_of_another_shape_passes_through_untouched(
        self,
        monkeypatch: pytest.MonkeyPatch,
        player_loudness: dict[str, float],
        result: Any,
    ) -> None:
        monkeypatch.setattr(
            self.extractor, "_extract_player_responses", lambda *_a, **_k: result
        )
        youtube.capture_player_loudness()

        assert self.extractor._extract_player_responses() is result
        assert player_loudness == {}

    def test_an_extractor_error_is_still_the_extractors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def original(*_args: Any, **_kwargs: Any) -> Any:
            raise DownloadError("Video unavailable")

        monkeypatch.setattr(self.extractor, "_extract_player_responses", original)
        youtube.capture_player_loudness()

        with pytest.raises(DownloadError):
            self.extractor._extract_player_responses()

    def test_a_yt_dlp_without_the_seam_is_an_answer_not_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(self.extractor, "_extract_player_responses")

        assert youtube.capture_player_loudness() is False
        with patch("src.youtube.youtube_dl.YoutubeDL") as ydl:
            ydl.return_value.extract_info.return_value = {"id": "aaa", "url": "u"}
            extracted = _ytdlp_extract(ExtractRequest(url="u", opts={}))
        assert extracted is not None and "loudness_lkfs" not in extracted


class TestLiftPlayerLoudness:
    """Which served formats YouTube's figure describes."""

    @staticmethod
    def _lifted(player_loudness: dict[str, float], **node: Any) -> Optional[float]:
        player_loudness["aaa"] = -13.01
        info = {"id": "aaa", "format_id": "251", "format_note": "medium", **node}
        youtube._lift_player_loudness(info)
        return info.get("loudness_lkfs")

    @pytest.mark.parametrize("format_id", ["251", "140", "18", "93"])
    def test_the_only_audio_track_takes_it(
        self, player_loudness: dict[str, float], format_id: str
    ) -> None:
        """Whatever the encode: the muxed rungs carry the same track."""
        assert self._lifted(player_loudness, format_id=format_id) == -13.01

    def test_the_default_track_of_several_takes_it(
        self, player_loudness: dict[str, float]
    ) -> None:
        """Measured on three such videos: the figure is the default track's level."""
        assert (
            self._lifted(
                player_loudness,
                format_id="251-23",
                format_note="English (US) original (default), medium",
            )
            == -13.01
        )

    @pytest.mark.parametrize(
        "node",
        [
            # A dub is a different recording of the vocal.
            {"format_id": "251-4", "format_note": "Deutsch - dubbed, medium"},
            {"format_id": "251-4", "format_note": None},
            {"format_id": "251-4"},
            # Dynamic range compression changes the very thing measured.
            {"format_id": "251-drc", "format_note": "medium, DRC"},
            {"format_id": "251-drc-3", "format_note": "English (default), medium"},
            {"format_id": None},
            {"format_id": "http_opus_0_0"},
            {"id": "bbb"},
            {"id": None},
        ],
    )
    def test_any_other_serve_is_left_to_the_scan(
        self, player_loudness: dict[str, float], node: dict[str, Any]
    ) -> None:
        assert self._lifted(player_loudness, **node) is None


class TestExtractionCarriesPlayerLoudness:
    """The worker's half: the figure reaches the info-dict that crosses the pool
    boundary, for a link and for each result of a search."""

    @staticmethod
    def _extract(info: dict[str, Any], noted: list[Any]) -> Any:
        """Run _ytdlp_extract over a YoutubeDL that notes `noted` the way the
        extractor's wrapped step does mid-extraction."""

        def extract_info(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            youtube._note_player_loudness(noted)
            return info

        with patch("src.youtube.youtube_dl.YoutubeDL") as ydl:
            ydl.return_value.extract_info.side_effect = extract_info
            return _ytdlp_extract(ExtractRequest(url="u", opts={}))

    def test_a_link_carries_its_videos_figure(
        self, player_loudness: dict[str, float]
    ) -> None:
        extracted = self._extract(
            {"id": "aaa", "url": "https://cdn/a", "format_id": "251"},
            [_player_response("aaa", -13.01)],
        )
        assert extracted["loudness_lkfs"] == -13.01

    def test_each_search_result_carries_its_own(
        self, player_loudness: dict[str, float]
    ) -> None:
        extracted = self._extract(
            {
                "_type": "playlist",
                "entries": [
                    {"id": "aaa", "url": "https://cdn/a", "format_id": "251"},
                    None,
                    {"id": "bbb", "url": "https://cdn/b", "format_id": "140"},
                    {"id": "ccc", "url": "https://cdn/c", "format_id": "251"},
                ],
            },
            [_player_response("bbb", -8.29), _player_response("aaa", -13.01)],
        )
        figures = [e and e.get("loudness_lkfs") for e in extracted["entries"]]
        assert figures == [-13.01, None, -8.29, None]
        assert "loudness_lkfs" not in extracted

    def test_a_figure_does_not_outlive_its_extraction(
        self, player_loudness: dict[str, float]
    ) -> None:
        """A worker serves thousands of extractions, and a later one that came back
        without a player response must not inherit an earlier one's level."""
        player_loudness["aaa"] = -3.0
        player_loudness["zzz"] = -30.0

        extracted = self._extract(
            {"id": "aaa", "url": "https://cdn/a", "format_id": "251"}, []
        )

        assert "loudness_lkfs" not in extracted
        assert player_loudness == {}

    def test_the_figure_survives_slimming_and_the_cache_filter(
        self, player_loudness: dict[str, float]
    ) -> None:
        extracted = self._extract(
            _realistic_raw_info(id="aaa"), [_player_response("aaa", -13.01)]
        )
        assert extracted["loudness_lkfs"] == -13.01
        assert "formats" not in extracted


class TestEncodeBitrate:
    """What the encoder is asked for, which is only ever raised for a source that
    has something left to give: a ~130 kbps lossy serve saturates, so raising its
    target buys 0.0-0.3 dB, where a lossless one gains 2 dB at 256k."""

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            ({"acodec": "flac"}, 256),
            ({"acodec": "alac"}, 256),
            # WAV and AIFF report NO acodec: yt-dlp infers it from the extension
            # only for aac/opus/mp3/flac/vorbis. Measured against a real archive.org
            # WAV, which arrives acodec=None, ext='wav'.
            ({"ext": "wav"}, 256),
            ({"ext": "aiff"}, 256),
            ({"ext": "aif"}, 256),
            ({"acodec": "opus", "ext": "webm"}, None),
            ({"acodec": "mp3", "ext": "mp3"}, None),
            # m4a carries AAC as often as ALAC, and guessing lossless there would
            # triple the egress of every AAC file.
            ({"ext": "m4a"}, None),
            ({}, None),
        ],
        ids=[
            "flac-by-acodec",
            "alac-by-acodec",
            "wav-by-ext",
            "aiff-by-ext",
            "aif-by-ext",
            "opus",
            "mp3",
            "m4a-is-not-lossless",
            "nothing-known",
        ],
    )
    def test_only_a_lossless_source_raises_the_target(
        self, data: Any, expected: Optional[int]
    ) -> None:
        assert _encode_bitrate_kbps(data, channel_bitrate=256000) == expected

    @pytest.mark.parametrize(
        ("channel_bitrate", "expected"),
        [
            (64000, None),
            (128000, None),
            (129000, 129),
            (160000, 160),
            (256000, 256),
            (512000, 384),
            (None, None),
            (0, None),
        ],
        ids=[
            "below-the-default",
            "equal-to-the-default",
            "a-hair-above-is-taken-as-it-is",
            "above",
            "typical-boosted-tier",
            "capped-at-discords-ceiling",
            "not-connected",
            "zero",
        ],
    )
    def test_the_channel_bounds_it_and_384_caps_it(
        self, channel_bitrate: Optional[int], expected: Optional[int]
    ) -> None:
        """Below or equal to discord.py's own 128k is not a change worth making, and
        384k is Discord's ceiling — a 20 ms packet there is ~1 KB, clear of UDP
        fragmentation."""
        assert (
            _encode_bitrate_kbps({"acodec": "flac"}, channel_bitrate=channel_bitrate)
            == expected
        )

    def test_a_cache_hit_that_lost_ext_is_not_read_as_lossless(self) -> None:
        """The `audio_channels` trap, one field over: the gate reads `ext`, so a
        cached entry written without it would silently drop every WAV back to 128k.
        _STREAM_CACHE_FIELDS is what stops that, and this is the assertion that
        keeps them in step."""
        assert "ext" in _STREAM_CACHE_FIELDS
        # A cache entry from the build before `ext` was cached: acodec is the only
        # thing it carries about a WAV, and it carries None.
        entry: Any = {"acodec": None}
        assert _encode_bitrate_kbps(entry, channel_bitrate=256000) is None

    async def test_yt_stream_forwards_it_to_the_encoder(
        self, mock_ctx: MagicMock
    ) -> None:
        captured: dict[str, Any] = {}

        def capture_init(
            self: Any,
            url: str,
            *,
            codec: Optional[str] = None,
            bitrate: Optional[int] = None,
            **kwargs: Any,
        ) -> None:
            noop_ffmpeg_init(self)
            captured["codec"] = codec
            captured["bitrate"] = bitrate

        data = _fake_ytdl_data(acodec="flac", ext="flac", audio_channels=2)
        with (
            patch("src.youtube._ytdlp_extract", return_value=data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(
                QueueObject(
                    webpage_url="https://archive.org/a.flac",
                    title="Lossless",
                    requester=mock_ctx.author,
                ),
                AsyncMock(spec=discord.TextChannel),
                channel_bitrate=256000,
            )

        # A FLAC is never remuxed anyway — it is not Opus — so the encoder reads it.
        assert (captured["codec"], captured["bitrate"]) == (None, 256)

    async def test_an_opus_serve_stays_on_the_default(
        self, mock_ctx: MagicMock
    ) -> None:
        """And keeps the copy path, which discards the bitrate unread."""
        captured: dict[str, Any] = {}

        def capture_init(
            self: Any,
            url: str,
            *,
            codec: Optional[str] = None,
            bitrate: Optional[int] = None,
            **kwargs: Any,
        ) -> None:
            noop_ffmpeg_init(self)
            captured["codec"] = codec
            captured["bitrate"] = bitrate

        data = _fake_ytdl_data(
            acodec="opus", ext="webm", audio_channels=2, format_id="251"
        )
        with (
            patch("src.youtube._ytdlp_extract", return_value=data),
            patch.object(discord.FFmpegOpusAudio, "__init__", new=capture_init),
        ):
            await YTDL.yt_stream(
                QueueObject(
                    webpage_url="https://yt.com/v=x",
                    title="Song",
                    requester=mock_ctx.author,
                ),
                AsyncMock(spec=discord.TextChannel),
                channel_bitrate=256000,
            )

        assert (captured["codec"], captured["bitrate"]) == ("copy", None)


class TestUnknownOpusItagTripwire:
    """If YouTube starts serving an Opus itag the allowlist does not name, the song
    is re-encoded — a lossy generation for a source that could have been copied,
    and a silent step DOWN from the 251 it replaced. Nothing else would show it:
    the song plays, the span says `opus_passthrough=false`, and no one is looking."""

    def setup_method(self) -> None:
        youtube._UNKNOWN_OPUS_ITAG_WARNED.clear()

    def teardown_method(self) -> None:
        youtube._UNKNOWN_OPUS_ITAG_WARNED.clear()

    @staticmethod
    def _serve(**overrides: Any) -> Any:
        return {
            "acodec": "opus",
            "audio_channels": 2,
            "format_id": "774",
            "vcodec": "none",
            **overrides,
        }

    def test_an_unknown_opus_itag_warns_with_its_number(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve())
        assert "774" in caplog.text
        assert "not in the passthrough allowlist" in caplog.text

    def test_it_warns_once_per_itag_per_process(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A song every three minutes, for the life of the process."""
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                _record_serving_format(self._serve())
        assert caplog.text.count("not in the passthrough allowlist") == 1

    def test_an_allowlisted_itag_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(format_id="251"))
        assert "allowlist" not in caplog.text

    def test_an_allowlisted_itag_with_no_channel_count_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A cache entry written before `audio_channels` joined the stream fields
        reads as re-encode for the rest of its 30-minute TTL. That is a named itag,
        so it is not what this warns about — and the runbook's response, adding it
        to the allowlist, is a no-op for one already there."""
        serve = self._serve(format_id="251")
        serve.pop("audio_channels", None)
        with caplog.at_level(logging.WARNING):
            _record_serving_format(serve)
        assert "allowlist" not in caplog.text

    @pytest.mark.parametrize("format_id", ["\u0663\u0664", "\u0663\u0664-3"])
    def test_a_format_id_that_is_not_ascii_digits_is_silent(
        self, caplog: pytest.LogCaptureFixture, format_id: str
    ) -> None:
        """`str.isdigit()` alone admits Unicode decimal digits, which no itag is."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(format_id=format_id))
        assert "allowlist" not in caplog.text
        assert not youtube._UNKNOWN_OPUS_ITAG_WARNED

    @pytest.mark.parametrize("channels", [2, None])
    def test_a_covered_track_of_a_multi_track_video_is_silent(
        self, caplog: pytest.LogCaptureFixture, channels: Optional[int]
    ) -> None:
        """`251-23` is itag 251, which the gate copies — and with no channel count
        it is the same stale cache entry the bare itag is silent for."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(
                self._serve(format_id="251-23", audio_channels=channels)
            )
        assert "allowlist" not in caplog.text

    @pytest.mark.parametrize("format_id", ["774-3", "251-drc"])
    def test_a_suffixed_format_the_gate_refused_warns_with_its_whole_id(
        self, caplog: pytest.LogCaptureFixture, format_id: str
    ) -> None:
        """The suffix is what an operator needs: `774-3` is an unknown itag, and
        `251-drc` a known one in an encode the allowlist does not cover."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(format_id=format_id))
        assert f"Opus format {format_id}," in caplog.text
        assert "not in the passthrough allowlist" in caplog.text

    def test_soundclouds_named_opus_rung_is_silent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Opus, excluded, and correctly so — that rung is 64 kbps, below
        SoundCloud's own mp3. A tripwire that fires for it is noise."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(format_id="http_opus_0_0"))
        assert "allowlist" not in caplog.text

    def test_an_aac_serve_is_silent(self, caplog: pytest.LogCaptureFixture) -> None:
        """The muxed fallback rungs are already warned about by their own rule."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(acodec="mp4a.40.2", format_id="140"))
        assert "allowlist" not in caplog.text

    def test_a_multichannel_opus_serve_warns_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """itag 338 is 5.1 Opus, refused for a different clause and re-encoded for
        the same cost. The message carries the channel count so the two cases are
        distinguishable in the log."""
        with caplog.at_level(logging.WARNING):
            _record_serving_format(self._serve(format_id="338", audio_channels=6))
        assert "338" in caplog.text
        assert "audio_channels=6" in caplog.text
