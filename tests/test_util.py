"""Tests for src/util.py — queue formatting, the typing indicator, and logging
utilities."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from opentelemetry import trace as trace_api

from src import util
from tests.helpers import settle
from src.util import (
    verbatim_code,
    BAR_WIDTH,
    FOOTER_LIMIT,
    OWNER_LOOKUP_RETRY_SECS,
    current_traceparent,
    traceparent_context,
    _TYPING_HOLDS,
    _TYPING_TASKS,
    _typing_keepalive,
    background_typing,
    cancel_task,
    codeblock_fields,
    fmt_duration,
    fmt_seconds,
    get_logger,
    is_operator,
    join_footer,
    owner_lookup_backing_off,
    pluralize,
    progress_bar,
    progress_line,
    queue_message,
)


class TestSharedTyping:
    """One keepalive per channel, however many commands are waiting."""

    async def test_concurrent_holders_share_one_keepalive(self) -> None:
        ctx = MagicMock()
        ctx.channel.id = 7
        started = 0

        @contextlib.asynccontextmanager
        async def _typing() -> AsyncIterator[None]:
            nonlocal started
            started += 1
            yield

        ctx.typing = _typing
        async with background_typing(ctx):
            async with background_typing(ctx):
                await asyncio.sleep(0)
                assert started == 1  # not one POST per command
            await asyncio.sleep(0)
            # Still held: the first command returning must not blink the
            # indicator off while the second is still resolving.
            assert 7 in _TYPING_TASKS
        assert _TYPING_TASKS.get(7) is None
        assert 7 not in _TYPING_HOLDS  # and the refcount does not leak


class TestCancelTask:
    """Whose CancelledError it may swallow."""

    async def test_the_awaited_tasks_cancellation_is_swallowed(self) -> None:
        task = asyncio.create_task(asyncio.Event().wait())
        await asyncio.sleep(0)

        await cancel_task(task)  # no raise: this is the cancellation it asked for

        assert task.cancelled()

    async def test_the_callers_own_cancellation_is_not(self) -> None:
        """A prefetch pinned in the yt-dlp executor does not stop when asked, so
        the caller's own deadline fires while this await sits. Swallowed here,
        asyncio.timeout sees no exception to convert and never raises — the caller
        runs on past a bound it was told it had."""

        async def _pinned() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(5)  # the worker still holds it

        task = asyncio.create_task(_pinned())
        await asyncio.sleep(0)

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await cancel_task(task)

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


class TestQueueMessage:
    def test_empty_list_returns_empty_string(self) -> None:
        assert queue_message([]) == ""

    def test_two_items_shows_both(self) -> None:
        result = queue_message(["song_a", "song_b"])
        assert "1: song_a" in result
        assert "2: song_b" in result

    def test_five_items_shows_all_five(self) -> None:
        songs = [f"song{i}" for i in range(5)]
        result = queue_message(songs)
        lines = [line for line in result.split("\n") if line]
        assert len(lines) == 5
        assert "1: song0" in result
        assert "5: song4" in result

    def test_exactly_ten_items_no_ellipsis(self) -> None:
        songs = [f"track{i}" for i in range(10)]
        result = queue_message(songs)
        assert "..." not in result

    def test_exactly_ten_items_shows_all_ten(self) -> None:
        songs = [f"track{i}" for i in range(10)]
        result = queue_message(songs)
        lines = [line for line in result.split("\n") if line]
        assert len(lines) == 10

    def test_more_than_ten_items_appends_ellipsis(self) -> None:
        songs = [f"track{i}" for i in range(15)]
        result = queue_message(songs)
        assert "..." in result

    def test_more_than_ten_items_caps_at_ten_shown(self) -> None:
        songs = [f"track{i}" for i in range(20)]
        result = queue_message(songs)
        lines = [line for line in result.split("\n") if line and line != "..."]
        assert len(lines) == 10

    def test_numbering_starts_at_one(self) -> None:
        result = queue_message(["first", "second", "third"])
        assert result.startswith("1:")

    def test_songs_sliced_to_ten_before_processing(self) -> None:
        songs = [f"song{i}" for i in range(25)]
        result = queue_message(songs)
        assert "song15" not in result
        assert "song20" not in result

    def test_ten_long_titles_stay_inside_the_field_cap(self) -> None:
        # Ten 100-char titles composed to 1040 — past Discord's 1024 field cap,
        # which 400s the WHOLE send. For -remove that arrives after the songs are
        # gone from memory and Redis, so the user is told a destructive command
        # failed when it succeeded, with nothing to undo it.
        result = queue_message(["t" * 100 for _ in range(10)])
        assert len(result) <= 1024
        assert result.endswith("...")

    def test_a_length_overflow_still_names_what_it_can(self) -> None:
        # Dropped for length, not for count: some entries still render, and the
        # trailing mark says the list was cut.
        result = queue_message(["x" * 200 for _ in range(10)])
        assert len(result) <= 1024
        assert result.startswith("1: ")
        assert result.endswith("...")

    def test_one_oversized_title_is_truncated_not_dropped(self) -> None:
        # An empty field would say nothing at all about what was taken.
        result = queue_message(["y" * 5000])
        assert 0 < len(result) <= 1024
        assert result.startswith("1: ")


class TestGetLogger:
    def test_returns_structlog_logger(self) -> None:
        logger = get_logger("test.module")
        # structlog returns a lazy proxy — not a stdlib Logger
        assert not isinstance(logger, logging.Logger)
        assert hasattr(logger, "info") and hasattr(logger, "warning")

    def test_logging_methods_are_callable(self) -> None:
        logger = get_logger("test.callable")
        assert callable(logger.info)
        assert callable(logger.warning)
        assert callable(logger.error)
        assert callable(logger.debug)

    def test_logging_does_not_raise(self) -> None:
        logger = get_logger("test.no_raise")
        logger.info("test message", key="value")

    def test_calling_twice_returns_functional_loggers(self) -> None:
        logger_a = get_logger("test.no_dup")
        logger_b = get_logger("test.no_dup")
        # Both proxies are usable; no errors on repeated calls
        logger_a.info("from a")
        logger_b.info("from b")

    def test_different_names_return_different_loggers(self) -> None:
        logger_a = get_logger("module.a")
        logger_b = get_logger("module.b")
        assert logger_a is not logger_b
        assert logger_a.name != logger_b.name


class TestPluralize:
    """The one noun-form helper. Every embed and command line that used to spell
    `f"song{'s' if n != 1 else ''}"` inline routes through this, so its
    boundaries are user-visible text in ~7 places."""

    @pytest.mark.parametrize(
        "count,expected",
        [
            (1, "song"),
            (2, "songs"),
            (0, "songs"),  # English pluralizes zero — "0 songs", not "0 song"
            (-1, "songs"),
            (100, "songs"),
        ],
    )
    def test_only_exactly_one_is_singular(self, count: int, expected: str) -> None:
        """The rule is `count == 1`, not `count <= 1`: 0 and -1 separate the two,
        since `<= 1` renders "0 song" / "-1 song" and passes every other test."""
        assert pluralize(count, "song") == expected

    def test_plural_override_used_for_irregulars(self) -> None:
        assert pluralize(2, "person", "people") == "people"

    def test_plural_override_ignored_when_singular(self) -> None:
        assert pluralize(1, "person", "people") == "person"

    @pytest.mark.parametrize("count", [0, -1, 3])
    def test_plural_override_applies_to_every_non_one_count(self, count: int) -> None:
        """The override must not be reachable only via count > 1 — the zero and
        negative paths share the same branch and were previously unexercised."""
        assert pluralize(count, "person", "people") == "people"

    def test_explicit_none_plural_falls_back_to_s_suffix(self) -> None:
        """`plural=None` must mean "derive it", not "return None"."""
        assert pluralize(3, "song", None) == "songs"

    def test_empty_plural_override_is_honored_not_treated_as_missing(self) -> None:
        """`plural=""` is falsy but explicitly passed. The implementation tests
        `is not None`, so it must be respected; an `if plural:` regression would
        silently emit "s" instead."""
        assert pluralize(3, "song", "") == ""

    def test_singular_returned_verbatim(self) -> None:
        """No suffix logic on the singular branch — multi-word nouns survive."""
        assert pluralize(1, "queued song") == "queued song"


class TestFmtDuration:
    """The one clock formatter — progress bar, queue/pause/skip lines, history,
    and YTDL.duration_label all render through this."""

    def test_minutes_seconds(self) -> None:
        assert fmt_duration(225) == "3:45"

    def test_hours_zero_pads_minutes_and_seconds(self) -> None:
        assert fmt_duration(3725) == "1:02:05"

    def test_zero(self) -> None:
        assert fmt_duration(0) == "0:00"

    def test_negative_clamps_to_zero(self) -> None:
        assert fmt_duration(-5) == "0:00"

    def test_under_a_minute(self) -> None:
        assert fmt_duration(7) == "0:07"

    def test_exactly_one_hour(self) -> None:
        # Boundary: the hours branch must engage at exactly 3600, not above it.
        assert fmt_duration(3600) == "1:00:00"

    def test_minute_rollover_pads_seconds(self) -> None:
        assert fmt_duration(61) == "1:01"


class TestFmtSeconds:
    """The seconds renderer the -settings registry uses: it must read back as the
    same float, so nothing a card prints is refused when typed back."""

    @pytest.mark.parametrize(
        ("secs", "text"),
        [
            (3, "3s"),
            (3.0, "3s"),
            (0.5, "0.5s"),
            (0.25, "0.25s"),
            (0.05, "0.05s"),
            (120, "120s"),
        ],
    )
    def test_renders_the_shortest_form(self, secs: float, text: str) -> None:
        assert fmt_seconds(secs) == text

    @pytest.mark.parametrize("secs", [0.05, 0.1, 0.25, 0.5, 3, 60, 120, 600])
    def test_reads_back_as_the_same_float(self, secs: float) -> None:
        assert float(fmt_seconds(secs).removesuffix("s")) == secs


class TestCodeblockFields:
    def test_short_block_is_one_field(self) -> None:
        fields = codeblock_fields("Config", ["a", "b"])
        assert fields == [("Config", "```\na\nb\n```")]

    def test_long_block_splits_rather_than_truncating(self) -> None:
        """Discord's field cap is 1024. A config listing clipped in place would
        read as a complete one, which is worse than showing none."""
        lines = [f"KNOB_{i:03d}  value" for i in range(120)]
        fields = codeblock_fields("Config", lines)
        assert len(fields) > 1
        assert all(len(value) <= 1024 for _, value in fields)
        assert fields[1][0] == "Config (cont.)"
        rendered = "".join(value for _, value in fields)
        for line in lines:
            assert line in rendered


class TestIsOperator:
    """The operator check -debug, -ping and -settings share. It never raises, and a
    lookup that raised is not repeated for OWNER_LOOKUP_RETRY_SECS."""

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        # util's own reference only: the event loop reads time.monotonic too.
        now = [1000.0]
        monkeypatch.setattr("src.util.time", SimpleNamespace(monotonic=lambda: now[0]))
        return now

    async def test_it_answers_what_is_owner_answers(self) -> None:
        ctx = MagicMock()
        ctx.bot.is_owner = AsyncMock(return_value=True)
        assert await is_operator(ctx) is True
        ctx.bot.is_owner = AsyncMock(return_value=False)
        assert await is_operator(ctx) is False
        assert owner_lookup_backing_off() is False

    async def test_a_raising_lookup_denies_without_asking_again_for_a_minute(
        self, clock: list[float]
    ) -> None:
        """is_owner() RAISES when application_info() fails. Each attempt is a REST
        call discord.py retries for ~25s, so a Discord outage must not cost one per
        command."""
        ctx = MagicMock()
        ctx.bot.is_owner = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=503), "boom")
        )
        assert await is_operator(ctx) is False
        assert owner_lookup_backing_off() is True

        clock[0] += OWNER_LOOKUP_RETRY_SECS - 1
        assert await is_operator(ctx) is False
        ctx.bot.is_owner.assert_awaited_once()

        clock[0] += 1
        ctx.bot.is_owner = AsyncMock(return_value=True)
        assert owner_lookup_backing_off() is False
        assert await is_operator(ctx) is True
        ctx.bot.is_owner.assert_awaited_once()

    async def test_cancellation_is_not_a_failed_lookup(
        self, clock: list[float]
    ) -> None:
        ctx = MagicMock()
        ctx.bot.is_owner = AsyncMock(side_effect=asyncio.CancelledError)
        with pytest.raises(asyncio.CancelledError):
            await is_operator(ctx)
        assert owner_lookup_backing_off() is False


class TestTraceparentRoundTrip:
    """How a span context crosses the stream cache and comes back as a link."""

    @staticmethod
    def _span(trace_id: int) -> trace_api.NonRecordingSpan:
        return trace_api.NonRecordingSpan(
            trace_api.SpanContext(
                trace_id=trace_id,
                span_id=0x00F067AA0BA902B7,
                is_remote=False,
                trace_flags=trace_api.TraceFlags(trace_api.TraceFlags.SAMPLED),
            )
        )

    def test_it_round_trips_a_span(self) -> None:
        trace_id = 0x4BF92F3577B34DA6A3CE929D0E0E4736
        with trace_api.use_span(self._span(trace_id), end_on_exit=False):
            carried = current_traceparent()
        assert carried.startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")
        ctx = traceparent_context(carried)
        assert ctx is not None and ctx.trace_id == trace_id
        # is_remote marks it as arriving from elsewhere, which a link's context is.
        assert ctx.is_remote

    def test_no_span_carries_nothing(self) -> None:
        """Reachable: prewarm, a cache write outside any command, the whole suite."""
        assert current_traceparent() == ""

    def test_an_absent_or_broken_value_is_no_link(self) -> None:
        """A pre-feature cache entry has no traceparent, and a truncated one must
        not raise on the playback path — both are simply "nothing to link"."""
        assert traceparent_context("") is None
        assert traceparent_context("not-a-traceparent") is None
        assert traceparent_context("00-" + "0" * 32 + "-" + "0" * 16 + "-01") is None


class TestJoinFooter:
    """The one definition of how an embed's own footer and debug mode's suffix share
    a footer. Three seams write one (both decoration seams and the two dashboards),
    and a seam that joined them differently would put the mark somewhere else."""

    def test_the_suffix_takes_its_own_line(self) -> None:
        assert join_footer("environment: test", "\U0001f41e shard 0") == (
            "environment: test\n\U0001f41e shard 0"
        )

    def test_a_lone_suffix_is_the_whole_footer(self) -> None:
        assert join_footer("", "\U0001f41e shard 0") == "\U0001f41e shard 0"

    def test_a_lone_base_is_returned_unjoined(self) -> None:
        assert join_footer("environment: test", "") == "environment: test"

    def test_two_empty_sides_stay_empty(self) -> None:
        assert join_footer("", "") == ""

    def test_the_clip_falls_on_the_base(self) -> None:
        """Clipping the join instead would take the break and the head of the suffix,
        putting both footers back on one line."""
        suffix = "\U0001f41e shard 0"
        text = join_footer("B" * FOOTER_LIMIT, suffix)
        assert len(text) == FOOTER_LIMIT
        assert text.endswith(f"\n{suffix}")
        assert text.startswith("BB")

    def test_a_suffix_with_no_room_left_drops_the_base(self) -> None:
        """truncate() to a limit of zero returns an ellipsis on a nearly whole string,
        so clamping the width alone would return a footer over the limit."""
        text = join_footer("B" * 400, "S" * FOOTER_LIMIT)
        assert len(text) == FOOTER_LIMIT
        assert "B" not in text


class TestBackgroundTyping:
    """Typing indicator must never delay the command body."""

    async def test_body_runs_while_first_typing_post_is_in_flight(
        self, mock_ctx: MagicMock
    ) -> None:
        post_started = asyncio.Event()
        release_post = asyncio.Event()

        async def slow_post() -> None:
            post_started.set()
            await release_post.wait()

        mock_ctx.typing.return_value.__aenter__ = AsyncMock(side_effect=slow_post)

        async with background_typing(mock_ctx):
            # The body is executing while the POST is still blocked — the ~500ms
            # first POST no longer serializes ahead of the work.
            await asyncio.wait_for(post_started.wait(), timeout=1)
            assert not release_post.is_set()

    async def test_cancel_during_first_post_never_enters_typing_cm(
        self, mock_ctx: MagicMock
    ) -> None:
        """Exiting while the first POST is in flight must not leak the keepalive:
        the CM never entered, so __aexit__ is never called (the AttributeError
        hazard of driving __aenter__/__aexit__ manually cannot occur)."""
        post_started = asyncio.Event()

        async def hung_post() -> None:
            post_started.set()
            await asyncio.sleep(3600)

        mock_ctx.typing.return_value.__aenter__ = AsyncMock(side_effect=hung_post)

        async with background_typing(mock_ctx):
            await asyncio.wait_for(post_started.wait(), timeout=1)
        await asyncio.sleep(0)  # let the cancelled keepalive task unwind
        mock_ctx.typing.return_value.__aexit__.assert_not_awaited()

    async def test_typing_cm_exited_after_body_completes(
        self, mock_ctx: MagicMock
    ) -> None:
        exited = asyncio.Event()
        mock_ctx.typing.return_value.__aexit__ = AsyncMock(
            side_effect=lambda *a: exited.set()
        )
        entered = asyncio.Event()
        mock_ctx.typing.return_value.__aenter__ = AsyncMock(
            side_effect=lambda: entered.set()
        )

        async with background_typing(mock_ctx):
            await asyncio.wait_for(entered.wait(), timeout=1)
        # Cancellation unwinds through the async with → indicator dropped promptly.
        await asyncio.wait_for(exited.wait(), timeout=1)
        mock_ctx.typing.return_value.__aexit__.assert_awaited_once()

    async def test_typing_failure_never_surfaces_into_command_body(
        self, mock_ctx: MagicMock
    ) -> None:
        mock_ctx.typing.side_effect = RuntimeError("typing endpoint down")

        async with background_typing(mock_ctx):
            await asyncio.sleep(0)  # let the keepalive task hit the failure
            await asyncio.sleep(0)
        # No exception propagates; the command body is unaffected.

    async def test_body_exception_still_cancels_keepalive(
        self, mock_ctx: MagicMock
    ) -> None:
        entered = asyncio.Event()
        exited = asyncio.Event()
        mock_ctx.typing.return_value.__aenter__ = AsyncMock(
            side_effect=lambda: entered.set()
        )
        mock_ctx.typing.return_value.__aexit__ = AsyncMock(
            side_effect=lambda *a: exited.set()
        )

        with pytest.raises(ValueError):
            async with background_typing(mock_ctx):
                await asyncio.wait_for(entered.wait(), timeout=1)
                raise ValueError("command body blew up")
        await asyncio.wait_for(exited.wait(), timeout=1)


class TestTypingKeepaliveCancellation:
    """_typing_keepalive must catch Exception only and let CancelledError propagate.

    Statement coverage cannot see the distinction — one `except` line serves both
    arms, so a handler that also swallows CancelledError reports as covered while
    completing the task *normally*. These assert `task.cancelled()`, the only
    observable that separates the two; `done()` is true either way."""

    async def test_cancelled_keepalive_ends_cancelled_not_completed(
        self, mock_ctx: MagicMock
    ) -> None:
        """cancel() must leave the task cancelled, not just done(). Swallowing
        CancelledError makes cooperative cancellation a lie: task.cancelled() is
        False, and a cancellation aimed at an enclosing scope stops here."""
        task = asyncio.create_task(_typing_keepalive(mock_ctx))
        await asyncio.sleep(0)  # let it reach the sleep(3600)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert task.cancelled(), (
            "keepalive completed normally instead of ending cancelled — "
            "the handler is swallowing CancelledError"
        )
        # done() alone cannot tell the two apart; that is why it is not the assert.
        assert task.done()

    async def test_cancellation_still_exits_the_typing_cm(
        self, mock_ctx: MagicMock
    ) -> None:
        """Letting CancelledError propagate must not skip Typing.__aexit__ — the
        `async with` unwind is what drops the indicator, and skipping it leaves the
        bot apparently typing forever after every command."""
        exited = asyncio.Event()
        entered = asyncio.Event()
        mock_ctx.typing.return_value.__aenter__ = AsyncMock(
            return_value=None, side_effect=lambda: entered.set()
        )
        # return_value=None is required for any cancellation assert through this
        # CM: an __aexit__ returning a truthy value suppresses the exception being
        # unwound, so a bare AsyncMock() eats the CancelledError and fails the assert
        # below for an unrelated reason. Real Typing.__aexit__ returns None.
        mock_ctx.typing.return_value.__aexit__ = AsyncMock(
            return_value=None, side_effect=lambda *a: exited.set()
        )

        task = asyncio.create_task(_typing_keepalive(mock_ctx))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        await asyncio.wait_for(exited.wait(), timeout=1)
        mock_ctx.typing.return_value.__aexit__.assert_awaited_once()
        assert task.cancelled()

    async def test_cosmetic_typing_failure_is_still_swallowed(
        self, mock_ctx: MagicMock
    ) -> None:
        """The Exception arm must survive: typing failures stay invisible."""
        mock_ctx.typing.side_effect = RuntimeError("typing endpoint down")

        task = asyncio.create_task(_typing_keepalive(mock_ctx))
        await task  # must not raise

        assert task.done() and not task.cancelled()
        assert task.exception() is None

    async def test_base_exception_is_not_swallowed(self, mock_ctx: MagicMock) -> None:
        """Only Exception is cosmetic; a BaseException must propagate — CancelledError
        is one, so this pins the general rule. A custom subclass rather than
        SystemExit: asyncio re-raises SystemExit/KeyboardInterrupt into the loop,
        escaping pytest.raises for reasons unrelated to this handler."""

        class Shutdown(BaseException):
            pass

        mock_ctx.typing.side_effect = Shutdown("shutting down")

        task = asyncio.create_task(_typing_keepalive(mock_ctx))
        with pytest.raises(Shutdown):
            await task

    async def test_background_typing_leaves_its_keepalive_cancelled(
        self, mock_ctx: MagicMock
    ) -> None:
        """End-to-end: the task background_typing() spawns and cancels on exit
        must settle as cancelled. background_typing does not await it, so this
        is the only place the contract is observable from outside."""
        spawned: list[asyncio.Task[Any]] = []
        real_create_task = asyncio.create_task

        def capture(coro: Any, **kw: Any) -> asyncio.Task[Any]:
            task = real_create_task(coro, **kw)
            spawned.append(task)
            return task

        with patch("src.util.asyncio.create_task", side_effect=capture):
            async with background_typing(mock_ctx):
                await asyncio.sleep(0)

        assert len(spawned) == 1
        keepalive = spawned[0]
        with contextlib.suppress(asyncio.CancelledError):
            await keepalive
        assert keepalive.cancelled()


class TestJoinTask:
    """The signal-and-await join. cancel_task has a class for the same contract;
    this one shipped with both of its exception arms unexecuted."""

    async def test_a_task_that_raises_is_logged_and_swallowed(self) -> None:
        """A background task's failure must not become the joiner's, which is
        already unwinding — often inside a finally, often with a real error
        already propagating."""

        async def _boom() -> None:
            raise RuntimeError("background boom")

        task = asyncio.create_task(_boom())
        with patch.object(util.log, "warning") as warned:
            await util.join_task(task)
        assert "background boom" in str(warned.call_args)

    async def test_a_task_cancelled_from_elsewhere_is_not_the_joiners_problem(
        self,
    ) -> None:
        """Someone else cancelled the joined task. The joiner was not cancelled,
        so it carries on: swallowing here is the point of the helper."""

        async def _park() -> None:
            await asyncio.sleep(3600)

        task = asyncio.create_task(_park())
        await asyncio.sleep(0)
        task.cancel()
        await util.join_task(task)
        assert task.cancelled()

    async def test_the_joiners_own_cancellation_is_re_raised(self) -> None:
        """The other arm, and the one that matters: a joiner that swallows its own
        cancellation returns normally from a cancelled task, which stalls the
        shutdown gather that cancelled it."""
        started = asyncio.Event()

        async def _park() -> None:
            await asyncio.sleep(3600)

        async def _joiner() -> None:
            task = asyncio.create_task(_park())
            started.set()
            await util.join_task(task)

        joining = asyncio.create_task(_joiner())
        async with asyncio.timeout(2):
            await started.wait()
        await settle()
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
        assert joining.cancelled()

    async def test_the_joined_task_is_shielded_from_the_joiners_cancellation(
        self,
    ) -> None:
        """Task.cancel() cancels whatever the task is waiting ON, and `await task`
        makes the joined task the _fut_waiter — so an unshielded join cancels the
        very task it promises not to cancel, mid-cleanup."""
        started = asyncio.Event()
        release = asyncio.Event()
        joined: list[asyncio.Task[None]] = []

        async def _work() -> None:
            await release.wait()

        async def _joiner() -> None:
            task = asyncio.create_task(_work())
            joined.append(task)
            started.set()
            await util.join_task(task)

        joining = asyncio.create_task(_joiner())
        async with asyncio.timeout(2):
            await started.wait()
        await settle()
        joining.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joining
        release.set()
        # Finished rather than cancelled: a flag set in a finally runs on either
        # ending, so only the task's own outcome tells the two apart.
        async with asyncio.timeout(2):
            await asyncio.wait(joined)
        assert not joined[0].cancelled()


class TestProgressBar:
    @pytest.mark.parametrize(
        "ratio,expected",
        [
            (0.0, "🔘" + "⬜" * 9),
            (0.5, "🟦" * 5 + "🔘" + "⬜" * 4),
            (11 / 12, "🟦" * 9 + "🔘"),
            (1.0, "🟦" * 9 + "🔘"),
        ],
    )
    def test_head_reserves_the_last_cell(self, ratio: float, expected: str) -> None:
        assert progress_bar(ratio) == expected

    @pytest.mark.parametrize("width,expected", [(0, ""), (1, "🔘"), (3, "🟦🟦🔘")])
    def test_narrow_widths(self, width: int, expected: str) -> None:
        """width=0 renders rather than raising, and a width of one is the head."""
        assert progress_bar(1.0, width=width) == expected

    @pytest.mark.parametrize("ratio", [-0.5, 1.5, 12.0])
    def test_a_ratio_outside_zero_to_one_is_clamped(self, ratio: float) -> None:
        """A replayed progress stream reports past its own total, and the
        renderer must not run off the end of the bar."""
        bar = progress_bar(ratio)
        assert len(bar) == BAR_WIDTH
        assert bar in ("🔘" + "⬜" * 9, "🟦" * 9 + "🔘")

    def test_the_default_width_is_the_shared_constant(self) -> None:
        assert len(progress_bar(0.5)) == BAR_WIDTH


def _clock(secs: float) -> str:
    return fmt_duration(int(secs))


def _cells(line: str) -> str:
    """The glyph run between the two backticked labels."""
    return line.split("`")[2].strip()


class TestProgressLine:
    """The Now Playing bar's shape, shared by the NP card (clock labels) and the
    queue-progress card (song counts)."""

    def test_empty_string_without_a_positive_total(self) -> None:
        assert progress_line(0.0, 0, label=_clock) == ""
        assert progress_line(10.0, -1, label=_clock) == ""

    def test_labels_both_ends_around_the_bar(self) -> None:
        assert progress_line(65.0, 200, label=_clock) == (
            "`1:05` " + progress_bar(65 / 200) + " `3:20`"
        )

    def test_head_at_start_when_the_position_is_zero(self) -> None:
        line = progress_line(0.0, 200, label=_clock)
        assert line.startswith("`0:00`")
        assert _cells(line) == "🔘" + "⬜" * 9

    def test_head_at_end_when_the_position_equals_the_total(self) -> None:
        assert _cells(progress_line(200.0, 200, label=_clock)) == "🟦" * 9 + "🔘"

    def test_head_roughly_midpoint_at_half(self) -> None:
        assert _cells(progress_line(100.0, 200, label=_clock)) == (
            "🟦" * 5 + "🔘" + "⬜" * 4
        )

    def test_a_position_past_the_total_is_clamped_bar_and_label(self) -> None:
        """Imprecise duration metadata plus a -ss start offset can push the raw
        position past the reported duration; the left label must never read past
        the right one (e.g. `4:05 … 4:02`)."""
        line = progress_line(250.0, 200, label=_clock)
        assert line.startswith("`3:20`")
        assert "`4:10`" not in line
        assert _cells(line) == "🟦" * 9 + "🔘"

    def test_a_negative_position_is_clamped_bar_and_label(self) -> None:
        line = progress_line(-5.0, 200, label=_clock)
        assert line.startswith("`0:00`")
        assert _cells(line).startswith("🔘")

    def test_width_is_customizable_and_defaults_to_the_shared_constant(self) -> None:
        assert len(_cells(progress_line(0.0, 200, label=_clock, width=5))) == 5
        assert len(_cells(progress_line(0.0, 200, label=_clock))) == BAR_WIDTH

    def test_a_count_label_formats_both_ends(self) -> None:
        """The queue-progress card's label: nothing clock-shaped leaks in."""
        assert progress_line(335, 1671, label=lambda n: str(int(n))) == (
            "`335` " + progress_bar(335 / 1671) + " `1671`"
        )


class TestVerbatimCode:
    def test_the_text_is_not_escaped(self) -> None:
        """Discord shows a code span literally, so an escape is copied with it."""
        assert verbatim_code("a_b*c", 20) == "`a_b*c`"

    @pytest.mark.parametrize("text", ["a`b", "a\nb", "a\x00b", "x" * 21])
    def test_what_a_span_cannot_hold_is_refused(self, text: str) -> None:
        assert verbatim_code(text, 20) is None
