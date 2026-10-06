"""Shared fixtures for the discord-music-bot test suite."""

import functools
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any, Optional, cast
from collections.abc import AsyncIterator, Callable, Iterator
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import aiohttp
import discord
import fakeredis
import pytest

from src import play_pipeline, util
import structlog
from fakeredis.model import StreamEntryKey, XStream
from redis.asyncio import Redis

import src.spotify as spotify_mod
import src.short_links as short_links_mod
import src.youtube as youtube_mod
from src.config import SpotifyStatus
from src.debug import DebugSettings
from src.musicbot import MusicBot
from src.play_placement import PlayRegistry
from src.recovery import VoiceWatchdog
from src.settings import GuildSettings
from src.musicplayer import MusicPlayer
from src.spotify import Spotify
from src.queue_item import QueueObject
from src.youtube import close_probe_session
from tests.helpers import (
    add_settings_state,
    give_queue_object,
    noop_ffmpeg_init,
    stub_create_task,
    tier_enabled,
)
from tests.mock_spec_cache import check_for_drift, install as install_mock_spec_cache

# Set at MODULE scope, not in a fixture: matplotlib reads MPLCONFIGDIR once, when it
# is first imported, so a per-test setenv would lose the race with whichever test
# imports it first. An unwritable config dir makes it fall back to a temp directory
# and warn per process; on a fresh checkout the first render also builds a font cache
# here, which is what would otherwise look like `just test` hanging. Third copy of
# this path — Dockerfile's test and runtime stages hold the other two (rule 6).
os.environ.setdefault("MPLCONFIGDIR", "/tmp/mplcache")

# At import, before any test module is collected, so module-level mocks are
# covered too. See tests/mock_spec_cache.py and
# docs/ARCHITECTURE.md#the-mock-spec-cache.
install_mock_spec_cache()


def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Refuse a `-m pg` / `-m redis` run that would skip the entire tier.

    An all-skipped tier exits 0 and looks green while invariants that live only
    there stop being checked — ON CONFLICT dedup, the -history tie-break, the
    schema lock, and everything fakeredis answers WRONGLY rather than not at all.
    Matches the marker as a WORD so `-m "pg and not slow"` cannot slip past, and
    shares tier_enabled() with the modules' skipif so the two cannot disagree.
    """
    enablers = {
        "pg": ("RUN_PG_TESTS", "POSTGRES_TEST_URL"),
        "redis": ("RUN_REDIS_TESTS", "REDIS_TEST_URL"),
        "ffmpeg": ("RUN_FFMPEG_TESTS",),
    }
    markexpr = config.option.markexpr
    selected = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", markexpr)) - {
        "and",
        "or",
        "not",
    }
    tiers = [t for t in enablers if t in selected]
    if len(tiers) != 1:
        # Zero tiers: an ordinary run, nothing to gate. More than one: the
        # expression selects a mix, so "every test would skip" is not what a
        # disabled tier means any more and the per-module skipif is the honest
        # reporter.
        return
    tier = tiers[0]
    names = enablers[tier]
    if tier_enabled(*names):
        return
    # A tier is enabled by its flag, or by a URL naming the server it needs. The
    # ffmpeg tier has no server, so it lists one name where the others list two
    # — hence the join rather than an unpack.
    how = " or ".join([f"{names[0]}=1"] + list(names[1:]))
    print(
        f"\nERROR: `-m {markexpr}` selects the {tier} tier but it is disabled, "
        f"so every test would skip.\n       Set {how}.",
        file=sys.stderr,
    )
    raise pytest.UsageError(f"{tier} tier selected but not enabled")


@pytest.fixture(autouse=True)
def no_leaked_progress_subscribers() -> Iterator[None]:
    """Assert every progress subscription was released, then clear.

    Same shape as the channel claim below: module state whose leak is silent. A
    stranded subscriber keeps receiving a later extraction's counts and moves a
    card nobody is looking at. One test asserted the dict empty; every other one
    could leave it dirty."""
    yield
    leaked = {k: len(v) for k, v in youtube_mod._PROGRESS_SUBSCRIBERS.items() if v}
    youtube_mod._PROGRESS_SUBSCRIBERS.clear()
    assert not leaked, f"progress subscribers not released: {leaked}"


@pytest.fixture(autouse=True)
def no_leaked_channel_claims() -> Iterator[None]:
    """Assert every per-channel claim was released, then clear.

    Process-wide state, like _TYPING_HOLDS: a leaked channel id silently
    suppresses that kind of message in that channel for the life of the process,
    and only an assertion can tell a released claim from a cleared one. Cleared
    before the assert so one leak cannot cascade into every later test."""
    yield
    leaked = {k: set(v) for k, v in util._CLAIMED_CHANNELS.items() if v}
    util._CLAIMED_CHANNELS.clear()
    assert not leaked, f"channel claims not released: {leaked}"


@pytest.fixture(autouse=True)
def reset_probe_streak() -> Iterator[None]:
    """Zero the process-wide unconfirmed-probe streak between tests.

    The streak is deliberately module-global (the condition it detects is
    process-wide), so without this one test's unconfirmed probes change how the NEXT
    test's cached URL is handled — order-dependent and silent.
    """
    import src.youtube as youtube

    youtube._unconfirmed_streak = 0
    # Same reason, one dict over: _INFLIGHT_EXTRACTS holds futures bound to the loop
    # that created them, and pytest-asyncio builds a new loop per test. A test that
    # abandons a leader would otherwise leave a key later tests await on — a hang in
    # an unrelated test, not a failure in the one that caused it.
    youtube._INFLIGHT_EXTRACTS.clear()
    yield
    youtube._INFLIGHT_EXTRACTS.clear()
    youtube._unconfirmed_streak = 0


@pytest.fixture(autouse=True)
def reset_spotify_walks() -> Iterator[None]:
    """The Spotify walk registry holds futures bound to the loop that created them,
    as _INFLIGHT_EXTRACTS does, and a left subscriber would feed a later test's
    card from an earlier test's walk."""
    import src.spotify as spotify

    spotify._INFLIGHT_PLAYLISTS.clear()
    spotify._PLAYLIST_SUBSCRIBERS.clear()
    yield
    spotify._INFLIGHT_PLAYLISTS.clear()
    spotify._PLAYLIST_SUBSCRIBERS.clear()


@pytest.fixture(autouse=True)
async def close_shared_http_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    """Close the process-lifetime HTTP sessions after every test.

    Production closes them in MusicBotApp.close() and the cog's unload; nothing
    calls those here, and a surviving ClientSession fails an unrelated later test
    through aiohttp's __del__ ResourceWarning. Wrapping _session_or_create covers
    a Spotify instance built inside a test body.
    """
    # close_probe_session() latches the module closed for good, which is right for
    # a process that exits after it and wrong for a suite that keeps going.
    monkeypatch.setattr(youtube_mod, "_probe_session_closed", False)
    monkeypatch.setattr(short_links_mod, "_session_closed", False)

    created: list[tuple[Any, Any]] = []
    original = spotify_mod.Spotify._session_or_create

    # wraps() so the spec cache sees through it: this is autouse, so Spotify is
    # monkeypatched for every test, and the cog fixtures below snapshot the class
    # while it is. unwrap() reaching `original` keeps that snapshot honest even if
    # the two ever differ in async-ness (tests/mock_spec_cache.py).
    @functools.wraps(original)
    def tracked(self: Any) -> Any:
        session = original(self)
        if not any(s is session for _, s in created):
            created.append((self, session))
        return session

    monkeypatch.setattr(spotify_mod.Spotify, "_session_or_create", tracked)

    yield

    try:
        for owner, session in created:
            # Only real sessions: a test-injected factory usually returns a mock,
            # whose close() is not awaitable.
            if isinstance(session, aiohttp.ClientSession) and not session.closed:
                await session.close()
            # Clear the handle too. _session_or_create refuses to rebuild after
            # aclose() and hands back whatever is stored otherwise, so an instance
            # outliving its test would otherwise be holding a closed session.
            owner._session = None
    finally:
        try:
            await close_probe_session()
        finally:
            await short_links_mod.close_session()


@pytest.fixture(autouse=True, scope="session")
def fail_on_stale_mock_spec_cache() -> Iterator[None]:
    """Fail the run if a spec class is still mutated at the end of the session.

    The cache snapshots `dir(spec)` the first time it sees a class and answers
    from that snapshot for the rest of the process, so a `patch.object` or
    `monkeypatch.setattr` on a spec class poisons every later mock of it. The
    failure is silent — a mock that is subtly wrong, not one that raises.

    This compares each entry against its class as it stands now, which catches a
    mutation that outlived the run and not one already reverted. Set
    MOCK_SPEC_CACHE_STRICT=1 to check where each entry is served instead; that
    covers the reverted case and names the test holding the patch, at the cost of
    the cache's speedup. See `check_for_drift` in tests/mock_spec_cache.py.
    """
    yield
    drift = check_for_drift()
    if drift:
        raise AssertionError(
            "tests/mock_spec_cache.py served stale spec data: a spec class was "
            "mutated after its first spec'd mock, so an unknown number of the "
            "mocks built in this run came from the pre-mutation snapshot.\n  "
            + "\n  ".join(drift)
        )


@pytest.fixture(autouse=True)
def use_thread_ytdlp_pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run yt-dlp extraction on an in-process ThreadPoolExecutor.

    Production pickles the submitted callable to a ProcessPoolExecutor worker; tests
    patch src.youtube._ytdlp_extract with MagicMocks that could never be pickled, so a
    thread pool is the only seam that honors the patch (fresh per test — the
    shutdown-path tests close it permanently). Consequence: no test through
    src.youtube spawns a worker process, so the pickle contract is asserted by
    TestProcessBoundaryContract and one test in tests/test_ytdlp_pool.py.
    """
    from concurrent.futures import ThreadPoolExecutor

    import src.youtube as youtube
    from src.ytdlp_pool import YtdlpPool

    pool = YtdlpPool(
        max_workers=4,
        executor_factory=lambda: ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="ytdlp-test"
        ),
    )
    monkeypatch.setattr(youtube, "ytdlp_pool", pool)
    yield
    pool.shutdown(wait=False)


@pytest.fixture(autouse=True)
def use_thread_chart_pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Render -analytics charts on an in-process ThreadPoolExecutor.

    Sibling of use_thread_ytdlp_pool, and autouse for the same reason rather than by
    convention: that fixture patches exactly ONE name (youtube.ytdlp_pool), so a
    second module-level pool gets no protection at all and any test reaching the
    command body would spawn a real worker — ~150ms of spawn plus ~1s of src.main
    re-import, x8 under xdist, and green the whole time.

    Patches src.chart_pool.chart_pool: the same name main.py closes and debug.py
    reads, both of which resolve it per call precisely so this fixture is seen. The
    real process boundary is covered by tests/test_chart_pool.py's
    TestRealWorkerProcess, which spawns a real worker and renders through it; the
    pickle round-trip covers the arguments that cross.
    """
    from concurrent.futures import ThreadPoolExecutor

    import src.chart_pool as chart_pool_mod
    from src.ytdlp_pool import YtdlpPool

    pool = YtdlpPool(
        max_workers=1,
        executor_factory=lambda: ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="chart-test"
        ),
        name="chart render",
    )
    monkeypatch.setattr(chart_pool_mod, "chart_pool", pool)
    yield
    pool.shutdown(wait=False)


@pytest.fixture(autouse=True)
def scrub_config_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the env the suite asserts against, whatever shell it runs in.

    `just test` does not load .env, so the exposure is an EXPORTED variable: a
    shell carrying a real POSTGRES_URL silently disables every default-credential
    test, one exporting the default flips them the other way (setenv still wins).

    HISTORY_ARCHIVE_ENABLED is pinned TRUE, deliberately INVERTING the ship
    default: the enabled path exercises strictly more code (outbox XADD, notify,
    drainer wiring) and hundreds of assertions encode it. Don't change this to
    the ship default — disabled-mode tests monkeypatch the flag per case and win
    over this fixture (same MonkeyPatch instance, later call).

    DEBUG_MODE is scrubbed rather than pinned, because here the ship default is
    the one hundreds of embed assertions encode: with it on, every embed the bot
    sends grows a debug footer — command responses, the Now Playing block at every
    render, and the player's own notices. Debug-on tests monkeypatch it (or set an override) per case.

    BOT_SETTINGS_OVERRIDES is scrubbed so a shell exporting `ignore` cannot turn
    every BotSettings test into a refusal.
    """
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.delenv("DEBUG_MODE", raising=False)
    monkeypatch.delenv("BOT_SETTINGS_OVERRIDES", raising=False)
    monkeypatch.setenv("HISTORY_ARCHIVE_ENABLED", "true")


@pytest.fixture(autouse=True)
def reset_owner_lookup_backoff() -> Iterator[None]:
    """Forget a failed owner lookup between tests. The deadline is module-global,
    so one test's raising is_owner would otherwise deny every operator check for
    the next 60s of the suite."""
    import src.util as util

    util._owner_lookup_retry_at = 0.0
    yield
    util._owner_lookup_retry_at = 0.0


@pytest.fixture(autouse=True, scope="session")
def configure_structlog_for_tests() -> None:
    """Configure structlog with minimal output for tests.

    Plain renderer instead of JSON so output is readable; no OTel context
    processor (there is no TracerProvider in tests).
    """
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )


@pytest.fixture(autouse=True)
def reset_structlog_contextvars() -> Iterator[None]:
    """Clear structlog context variables between every test.

    Otherwise bind_contextvars(guild_id=...) leaks into later tests.
    """
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


@pytest.fixture(autouse=True)
def settle_youtube_background_jobs() -> Iterator[None]:
    """Drain the two fire-and-forget registries src.youtube keeps between tests.

    Both outlive the call that started them by design — the stream-cache warm the
    reply does not wait for, and the source-cache revalidation served behind a stale
    hit. Each test gets its own event loop, so one left pending is a task destroyed
    on a closed loop, and its patches are long gone by the time it would run.
    """
    import src.youtube as youtube

    yield
    pending = [
        *youtube._INFLIGHT_STREAM_WARMS.values(),
        *youtube._SOURCE_REVALIDATIONS,
    ]
    for job in pending:
        job.cancel()
    youtube._INFLIGHT_STREAM_WARMS.clear()
    youtube._SOURCE_REVALIDATIONS.clear()


@pytest.fixture(autouse=True)
def clear_bot_knob_overrides() -> Iterator[None]:
    """Clear every config knob override after each test, pass or fail. Tests set
    one with the knob's set_override, which type-checks the value; an override left
    behind would reach every later test that reads the knob's accessor."""
    from src import config

    yield
    for knob in config.KNOBS.values():
        knob.clear_override()


@pytest.fixture
def mock_guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111111111111111111
    guild.voice_client = MagicMock(spec=discord.VoiceClient)
    guild.voice_client.is_playing.return_value = False
    guild.voice_client.is_paused.return_value = False
    # `channel` is set in VoiceClient.__init__, so spec= alone does not carry it,
    # and a connected client always has one. Discord's default tier.
    guild.voice_client.channel = MagicMock(spec=discord.VoiceChannel)
    guild.voice_client.channel.bitrate = 64000
    me = MagicMock(spec=discord.Member)
    me.id = 999999999999999999
    me.mention = "<@999999999999999999>"
    guild.me = me
    guild.owner = me
    return guild


@pytest.fixture
def mock_author() -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = 222222222222222222
    member.name = "testuser"
    # A real string, not left to the spec: HistoryEntry.requester_name reads this,
    # and orjson refuses a MagicMock — so every push_history in the suite would fail
    # to serialize and any assertion on guild:{id}:history would pass vacuously,
    # whether or not the write it means to pin was ever attempted.
    member.display_name = "testuser"
    member.mention = "<@222222222222222222>"
    member.voice = MagicMock()
    member.voice.channel = MagicMock(spec=discord.VoiceChannel)
    # Set explicitly, not left to the spec. `spec=discord.Member` auto-mocks
    # guild_permissions, so every attribute on it answers with a TRUTHY MagicMock —
    # a permission check would pass here even if the code had deleted it. A test
    # that means "denied" has to say so by setting this False.
    member.guild_permissions = MagicMock(spec=discord.Permissions)
    member.guild_permissions.manage_guild = True
    return member


@pytest.fixture
def mock_channel() -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    return channel


@pytest.fixture
def mock_message(mock_author: MagicMock, mock_channel: MagicMock) -> MagicMock:
    message = MagicMock(spec=discord.Message)
    message.author = mock_author
    message.channel = mock_channel
    # Present because Message carries one, not because the command path reads it:
    # parse_input takes its search from the bound argument alone. A test that wants
    # a specific input passes it as `url=`.
    message.content = "-play test song"
    message.add_reaction = AsyncMock()
    # A real tz-aware datetime, as discord.py derives from the message snowflake:
    # the enqueue paths take queued_at from here, and it lands in a timestamptz
    # column via HistoryEntry's epoch clamp, which raises on a MagicMock.
    message.created_at = datetime(2026, 7, 14, 20, 33, 20, tzinfo=timezone.utc)
    return message


@pytest.fixture
def mock_ctx(
    mock_guild: MagicMock,
    mock_author: MagicMock,
    mock_channel: MagicMock,
    mock_message: MagicMock,
) -> MagicMock:
    ctx = MagicMock()
    ctx.guild = mock_guild
    ctx.author = mock_author
    ctx.channel = mock_channel
    ctx.message = mock_message
    ctx.cog = MagicMock()
    # Explicit for the same reason as ctx.command.extras below: MusicPlayer takes
    # this mock as its cog, and a bare MagicMock's debug_settings.enabled() is
    # truthy, so every player-built embed in the suite would decorate with a Mock
    # runtime.
    ctx.cog.debug_settings.enabled = MagicMock(return_value=False)
    ctx.cog.debug_settings.snapshot = None
    # GuildSettings reads these off the cog at call time, and auto-vivified they
    # are a truthy redis it would write through and a MagicMock application id
    # HSET cannot encode. A real GuildSettings, not a spec'd mock: its accessors
    # then return registry defaults, and a test that needs a stored value seeds
    # it, so GuildConfig's domain check runs. This mock is the cog of every
    # player the suite builds, including the ones the real get_mp builds.
    ctx.cog.redis = None
    ctx.cog.mps = {}
    ctx.cog.bot.application_id = None
    ctx.cog.guild_settings = GuildSettings(ctx.cog)
    ctx.send = AsyncMock()
    ctx.typing = MagicMock()
    ctx.typing.return_value.__aenter__ = AsyncMock(return_value=None)
    ctx.typing.return_value.__aexit__ = AsyncMock(return_value=None)
    # Owner by default: on a self-hosted bot the application owner is the
    # operator, so it is the ordinary case for owner-gated commands (today,
    # -ping's default-password advisory). AsyncMock is required — a bare
    # MagicMock attribute is unawaitable and every such command dies with TypeError.
    ctx.bot.is_owner = AsyncMock(return_value=True)
    # Explicit, for the same reason mock_author pins guild_permissions: a bare
    # MagicMock answers `.extras.get("anything")` with a truthy mock, so every
    # command would look like it carried every flag. cog_before_invoke reads
    # `extras["skips_player_setup"]` to decide whether to skip get_mp(), and an
    # auto-mock there silently exempts the whole suite.
    ctx.command.extras = {}
    # A real name, not a MagicMock: check_voice_permissions keys its same-channel
    # exemption on it, and -play's insert re-runs that check against this author.
    ctx.command.name = "play"
    return ctx


@pytest.fixture
def mock_bot(mock_guild: MagicMock) -> MagicMock:
    bot = MagicMock()
    bot.guilds = [mock_guild]
    bot.latency = 0.05
    bot.is_closed.return_value = False
    bot.wait_until_ready = AsyncMock()
    # Declared, never auto-vivified: MusicPlayer.__init__ reads
    # bot.history_drainer, and an auto-vivified MagicMock answers `is not None`
    # with True — so every player would take the archive-enabled arm and the
    # disabled arm (the SHIP default) would be exercised by nothing. Dropping
    # musicplayer.py's None guard once passed the entire suite while bricking
    # every -play in the default configuration.
    bot.history_archive = MagicMock()
    bot.history_drainer = MagicMock()
    # None, for the same reason: cog_load hands an existing BotSettings this
    # session's debug-default, and a MagicMock there would turn debug mode on for
    # every guild. A bot that never logged in has no application id.
    bot.bot_settings = None
    bot.application_id = None
    # start() IS reached now: a command wrapper resolves its player as an argument,
    # so get_mp() runs on every path including the early returns a body used to take
    # before it. Without this the loop() coroutine is created, never scheduled by the
    # mock, and finalized by the GC — a "never awaited" warning that filterwarnings
    # turns into a failure on whichever test the collection lands in.
    bot.loop.create_task = stub_create_task()
    return bot


@pytest.fixture
def mock_song() -> MagicMock:
    """A mock YTDL-like song object with all metadata attributes."""
    song = MagicMock()
    song.title = "Test Song Title"
    requester = MagicMock()
    requester.mention = "<@123456>"
    requester.id = 123456
    requester.display_name = "TestUser"
    song.webpage_url = "https://www.youtube.com/watch?v=testid"
    song.duration_label = "0:03:30"
    song.uploader = "Test Channel"
    song.views = 1_000_000
    song.likes = 50_000
    song.dislikes = 500
    song.thumbnail = "https://img.youtube.com/vi/testid/0.jpg"
    song.duration_secs = 210
    song.elapsed_secs = 0.0
    song.start_offset = 0
    song.abr = 128
    song.asr = 44100
    song.acodec = "opus"
    # The ask, held as the queue object a real source holds and read through it,
    # so the interjection flags read False rather than a truthy MagicMock (which
    # trips the loop's start_paused/is_resume gates), the analytics and
    # query_source survive HistoryEntry's play_history clamps, which raise on a
    # MagicMock, and played_at starts unstamped for the loop's or-stamp to fill.
    # A test assigning any of them moves it on the entry, so a rebuild reading
    # song.queued sees what the test set.
    give_queue_object(
        song,
        QueueObject(
            webpage_url=song.webpage_url, title=song.title, requester=requester
        ),
    )
    # The cached info-dict a real YTDL keeps. A real dict, not a MagicMock: the loop
    # reads `traceparent` off it to link this song's trace to the extraction that
    # minted its URL, and a MagicMock there would be a str where a str is parsed.
    song.data = {}
    # Mirror the real YTDL.position_secs property (start_offset + elapsed_secs)
    # so tests that set either attribute get the derived position automatically.
    type(song).position_secs = PropertyMock(
        side_effect=lambda: song.start_offset + song.elapsed_secs
    )
    return song


@pytest.fixture
def mock_vc() -> MagicMock:
    vc = MagicMock(spec=discord.VoiceClient)
    vc.is_playing.return_value = True
    vc.is_paused.return_value = False
    return vc


@pytest.fixture
def live_song(mock_song: MagicMock) -> MagicMock:
    """mock_song with an ask worth carrying: a real origin link and persistence,
    so a rebuild that drops either fails a test instead of reading a truthy
    MagicMock."""
    mock_song.user_input = "https://open.spotify.com/playlist/live"
    mock_song.persisted = True
    return mock_song


@pytest.fixture
def replayer(mock_author: MagicMock) -> MagicMock:
    """The caller of -replay, distinct from whoever queued the live song: the
    replay is their ask and both the requester and the analytics must say so."""
    member = MagicMock(spec=discord.Member)
    member.id = 424242
    member.display_name = "Replayer"
    member.mention = "<@424242>"
    return member


def _patch_xadd_monotonic_ids() -> None:
    """Make a generated stream ID outrank every ID the stream ever issued.

    fakeredis derives the next `*` ID from the LIVE entries alone, so a stream
    drained to empty forgets its last ID and reissues one that is not greater —
    same millisecond, or any wall-clock step backwards. XREADGROUP `>` then
    skips that entry forever, because it does not outrank the group's
    last-delivered-id, and the drainer reports an empty cycle over a non-empty
    outbox. Real Redis keeps last_id independently of the entries.

    Divergence 6 in tests/test_redis_integration.py; still present in fakeredis
    2.37.0. Pinned by TestGeneratedStreamIds in tests/test_history_archive.py.
    """
    original = XStream.add

    def add(self: XStream, fields: Any, entry_key: Any = "*", **kwargs: Any) -> Any:
        key = entry_key.decode() if isinstance(entry_key, bytes) else entry_key
        if key in (None, "*") and self._last_generated_id is not None:
            last = StreamEntryKey.parse_str(self._last_generated_id)
            if last.ts >= int(1000 * time.time()):
                entry_key = f"{last.ts}-{last.seq + 1}"
        return original(self, fields, cast(str, entry_key), **kwargs)

    XStream.add = add  # type: ignore[method-assign]


_patch_xadd_monotonic_ids()


@pytest.fixture
async def fake_redis() -> AsyncIterator[Redis]:
    """In-memory Redis for tests. Async fixture so aclose() runs at teardown."""
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=False)
    yield client
    await client.aclose()


@pytest.fixture
def music_player(
    mock_bot: MagicMock,
    mock_guild: MagicMock,
    mock_channel: MagicMock,
    mock_ctx: MagicMock,
    fake_redis: Redis,
) -> MusicPlayer:
    """MusicPlayer on fake Redis; start() is not called — tests drive state directly.

    loop() blocks on both _restore_complete and the playback gate, and nothing
    here would ever set them (start() and the -join/-play call sites never run),
    so both are set. Tests exercising either race must clear them again first.
    """
    # The player's store and GuildSettings share cog.redis in production, so the
    # restore's SEED write lands on the server its tests read.
    mock_ctx.cog.redis = fake_redis
    mp = MusicPlayer(mock_bot, mock_guild, mock_channel, mock_ctx.cog, redis=fake_redis)
    mp._restore_complete.set()
    mp._playback_gate.set()
    return mp


@pytest.fixture
def spotify(fake_redis: Redis) -> Spotify:
    """Spotify instance with fake Redis cache and no blocking auth call at construction."""
    from unittest.mock import patch

    with patch.dict(
        "os.environ",
        {"SPOTIFY_CLIENT_ID": "test_id", "SPOTIFY_CLIENT_SECRET": "test_secret"},
    ):
        return Spotify(redis=fake_redis)


@pytest.fixture
def ytdl_instance(
    mock_channel: MagicMock, mock_author: MagicMock
) -> Callable[..., Any]:
    """Factory that creates a YTDL instance with FFmpegOpusAudio.__init__ patched out."""
    from unittest.mock import patch
    import discord as d
    from src.queue_item import QueueObject
    from src.youtube import YTDL, YTDLVideoInfo

    def _make(data: Optional[dict] = None, **carried: Any) -> Any:
        default_data = {
            "url": "https://r2.googlevideo.com/stream?expire=9999999999",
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
        if data:
            default_data.update(data)
        # Carried fields name the queue object the source plays, so a test can
        # drive the paths that read them back off a REAL YTDL rather than a mock
        # that invents whatever attribute it is asked for. `start_offset` is
        # spelled `ts` on the entry, as it is everywhere but the -ss boundary.
        if "start_offset" in carried:
            carried["ts"] = carried.pop("start_offset")
        queued = carried.pop("queued", None) or QueueObject(
            webpage_url=str(default_data["webpage_url"]),
            title=str(default_data["title"]),
            requester=carried.pop("requester", mock_author),
            **carried,
        )
        with patch.object(d.FFmpegOpusAudio, "__init__", new=noop_ffmpeg_init):
            return YTDL(
                mock_channel,
                default_data["url"],
                # Per-test overrides merge in above, so this is a plain dict by
                # construction; the cast is the info-dict shape assertion.
                data=cast(YTDLVideoInfo, default_data),
                queued=queued,
            )

    return _make


@pytest.fixture
def music_bot(mock_bot: MagicMock) -> MusicBot:
    """Minimal MusicBot instance bypassing __init__ Discord registration.

    Shared by tests/test_musicbot.py (commands) and tests/test_ping.py (dashboard).
    """
    cog = MusicBot.__new__(MusicBot)
    cog.bot = mock_bot
    cog.mps = {}
    cog._plays = PlayRegistry()
    # spec'd, not bare: it supplies the async doubles cog_unload awaits and
    # rejects an attribute Spotify does not have, which is how a renamed method
    # gets caught here rather than passing against a mock that invents it. spec
    # covers the class, so the credentials __init__ assigns are set by hand —
    # -ping reads them to tell "unconfigured" from "configured and rejected".
    cog.spotify = MagicMock(spec=Spotify)
    cog.spotify.client_id = "cid"
    cog.spotify.client_secret = "secret"
    cog.spotify_status = SpotifyStatus.ENABLED
    cog.redis = None
    # None, not a mock: this fixture builds the cog without __init__, so an unset
    # attribute raises AttributeError rather than returning None. Tests that care
    # about the Postgres row set their own archive (see TestPingReportsPostgres).
    cog.history_archive = None
    cog._active_spans = {}
    cog.voice_watchdog = VoiceWatchdog(cog)
    cog._restore_tasks = set()
    # Off, matching the ship default and the DEBUG_MODE scrub above: with debug
    # mode on, every embed grows a footer and the suite's embed assertions would be
    # asserting against decorated output everywhere. The mock cog used by player
    # tests is pinned separately, in mock_ctx — same hazard, different object.
    # Constructed, not hand-assembled: DebugSettings owns its own field set, so a
    # fixture that listed them would drift the moment one is added.
    cog.debug_settings = DebugSettings()
    cog.debug_settings._default = False
    add_settings_state(cog)
    return cog


# ── Cog fixtures with a live fakeredis ────────────────────────────────────────
# In conftest rather than test_musicbot.py because test_recovery.py drives the same
# cog: restore_guild takes it as a parameter, so both files need one built the same
# way. Divergent copies would let a recovery test pass against a cog shape the
# command tests no longer use.


@pytest.fixture
async def fake_redis_bot() -> AsyncIterator[Redis]:
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=False)
    yield client
    await client.aclose()


@pytest.fixture
def music_bot_with_redis(mock_bot: MagicMock, fake_redis_bot: Redis) -> MusicBot:
    cog = MusicBot.__new__(MusicBot)
    cog.bot = mock_bot
    cog.mps = {}
    cog._plays = PlayRegistry()
    # spec'd, not bare: it supplies the async doubles cog_unload awaits and
    # rejects an attribute Spotify does not have, which is how a renamed method
    # gets caught here rather than passing against a mock that invents it. spec
    # covers the class, so the credentials __init__ assigns are set by hand —
    # -ping reads them to tell "unconfigured" from "configured and rejected".
    cog.spotify = MagicMock(spec=Spotify)
    cog.spotify.client_id = "cid"
    cog.spotify.client_secret = "secret"
    cog.spotify_status = SpotifyStatus.ENABLED
    cog.redis = fake_redis_bot
    # None, not a mock, and set explicitly: this fixture builds the cog without
    # __init__, and _debug_inputs reads history_archive — left unset it would be an
    # AttributeError, and left a MagicMock it would fake an archive that is absent.
    cog.history_archive = None
    cog._active_spans = {}
    cog.voice_watchdog = VoiceWatchdog(cog)
    cog._restore_tasks = set()
    # Debug state, same shape __init__ builds. The cog reads these on every send and
    # now persists them, so a fixture without them tests a bot that cannot start.
    # Constructed, not hand-assembled: DebugSettings owns its own field set, so a
    # fixture that listed them would drift the moment one is added.
    cog.debug_settings = DebugSettings()
    cog.debug_settings._default = False
    add_settings_state(cog)
    return cog


_PLAY_STAGES = (
    "queue_source",
    "enqueue_single",
    "enqueue_playlist",
    "interject_flow",
    "_resolve_interjection_source",
)

# The cold-start teardown -play reaches through, stubbed by the routing tests the
# same way and restored for the same reason.
_PLAY_CMD_SEAMS = ("abandon_cold_start",)


@pytest.fixture(autouse=True)
def _restore_play_stages() -> Iterator[None]:
    """Put the pipeline's stage functions back after a test stubs them.

    They are module globals, so an assignment outlives the test that made it and the
    next one runs against the previous one's mock. Here rather than in one test file
    because -play, -playnow and the pipeline's own tests all stub them.
    """
    from src.commands import play as play_cmd

    saved = {name: getattr(play_pipeline, name) for name in _PLAY_STAGES}
    saved_cmd = {name: getattr(play_cmd, name) for name in _PLAY_CMD_SEAMS}
    yield
    for name, fn in saved.items():
        setattr(play_pipeline, name, fn)
    for name, fn in saved_cmd.items():
        setattr(play_cmd, name, fn)
