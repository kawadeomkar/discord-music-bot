"""Tests for src/guild_queue.py — the queue domain class.

Central property: after every operation the deque, the cursor and the Redis
mirror agree — I4, checked by _assert_mirror_matches. persisted=False items live
in memory only, by design, so the mirror is a subset rather than a copy."""

import redis.asyncio as aioredis
from dataclasses import replace
from typing import Any
import asyncio
import contextlib
import logging
from unittest.mock import MagicMock, patch

import pytest

from src.guild_queue import (
    _to_entry,
    _LREM_MAX_ENTRIES,
    _LREM_MAX_SHARE,
    _PUT_CHUNK,
    GuildQueue,
    RemoveArgs,
    RemoveMode,
    ShuffleOutcome,
    is_persisted,
    item_label,
    remove_matcher,
    split_remove_args,
)
from src.guild_state import SongQueueEntry, parse_queue_entry
from src.redis_client import GUILD_TTL, GuildRedisStore
from src.queue_item import QueueObject, SearchAsk
from src.sources import parse_input, played_id_of
from tests.helpers import (
    remove_by,
    queue_object,
    seed_queue,
    stub_requester,
    unresolved,
)


@pytest.fixture
def store(fake_redis: aioredis.Redis, mock_guild: MagicMock) -> GuildRedisStore:
    return GuildRedisStore(fake_redis, guild_id=mock_guild.id)


@pytest.fixture
def gq(mock_guild: MagicMock, store: GuildRedisStore) -> GuildQueue:
    return GuildQueue(mock_guild, store)


@pytest.fixture
def gq_no_redis(mock_guild: MagicMock) -> GuildQueue:
    return GuildQueue(mock_guild, None)


def _qobj(n: int, requester: Any, *, persisted: bool = True) -> QueueObject:
    return QueueObject(
        webpage_url=f"https://yt.com/v={n}",
        title=f"Song {n}",
        requester=requester,
        persisted=persisted,
    )


def _unresolved_entry(term: str = "x", **fields: Any) -> SongQueueEntry:
    """A queue entry for a collection track that has not resolved: no requester
    and no display fields, which is what a walk that named no row leaves."""
    return SongQueueEntry(
        webpage_url="",
        title="",
        requester_id=None,
        search=f"ytsearch:{term}",
        **fields,
    )


async def _assert_mirror_matches(
    gq: GuildQueue, fake_redis: aioredis.Redis, store: GuildRedisStore
) -> None:
    """I4: the Redis list equals the persisted subset of the deque, IN ORDER.

    Contents, not counts. A length-only check passes an ordering inversion, which
    is exactly what a wrong LREM produces — and the next commit-time LPOP then
    retires the entry at the head rather than its own."""
    items = gq.display_items()
    assert gq.qsize() == len(items) - gq._cursor
    stored = await fake_redis.lrange(store.queue_key(), 0, -1)
    assert stored == [_to_entry(i).to_redis() for i in items if is_persisted(i)]


# ── is_persisted ──────────────────────────────────────────────────────────────


class TestIsPersisted:
    def test_queue_object_reflects_flag(self, mock_author: MagicMock) -> None:
        assert is_persisted(_qobj(1, mock_author)) is True
        assert is_persisted(_qobj(1, mock_author, persisted=False)) is False

    def test_an_unresolved_item_is_always_persisted(self) -> None:
        assert is_persisted(unresolved("artist song")) is True

    def test_none_is_persisted(self) -> None:
        # The default for "no item to ask", which is what the ordinary dequeue
        # paths want. NOT because a caller passing None always holds a persisted
        # claim — the playback loop's prefetched branch passes None and can hold
        # an unpersisted one, which is why redis_pop_for takes an explicit
        # override rather than trusting this.
        assert is_persisted(None) is True


# ── put ───────────────────────────────────────────────────────────────────────


class TestPut:
    async def test_an_unpersisted_item_never_reaches_the_mirror(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """persisted=False means "no entry of mine is on that list" and redis_pop_for
        honours it at the dequeue, so writing one here would leave an entry nothing
        ever LPOPs — the mirror one ahead of memory forever."""
        await gq.put([_qobj(1, mock_author, persisted=False)])

        assert gq.display_size() == 1
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == []

    async def test_a_mixed_batch_mirrors_only_the_persisted_half(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        persisted = _qobj(2, mock_author)
        await gq.put([_qobj(1, mock_author, persisted=False), persisted])

        assert gq.display_size() == 2
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == [
            SongQueueEntry.from_queue_object(persisted).to_redis()
        ]

    async def test_single_syncs_all_three_legs(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        item = _qobj(1, mock_author)
        await gq.put([item])
        assert gq.qsize() == 1
        assert gq.display_items() == [item]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [SongQueueEntry.from_queue_object(item).to_redis()]
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_an_unpersisted_item_stays_out_of_the_mirror(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """persisted=False means the entry was already retired — the crash-recovered
        head, whose LPOP committed in the run that crashed. RPUSHing one writes an
        entry no dequeue will ever LPOP, leaving the mirror a permanent entry ahead
        of the deque."""
        keep = _qobj(1, mock_author)
        recovered = QueueObject(
            webpage_url="https://yt.com/v=crashed",
            title="Crashed",
            requester=mock_author,
            persisted=False,
        )
        await gq.put([keep, recovered])

        assert gq.display_items() == [keep, recovered]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [SongQueueEntry.from_queue_object(keep).to_redis()]

    async def test_batch_pushes_in_one_round_trip(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        recorded: list[str] = []
        original_batch = store.push_queue_batch
        original_single = store.push_queue

        # Return the wrapped result, never None: the push methods now answer
        # whether the write LANDED, and the queue reads that to decide whether the
        # mirror is dirty. A spy swallowing it makes every push look cut short.
        async def spy_batch(entries: Any) -> bool:
            recorded.append(f"batch:{len(entries)}")
            return await original_batch(entries)

        async def spy_single(entry: Any) -> bool:
            recorded.append("single")
            return await original_single(entry)

        store.push_queue_batch = spy_batch
        store.push_queue = spy_single
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)], batch=True)
        assert recorded == ["batch:2"]

    async def test_a_large_batch_is_pushed_in_chunks_that_yield(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Each chunk is its own round trip, so other coroutines run between them —
        every guild's song handoff and Now Playing edit included — and the list
        still ends up whole and in order."""
        monkeypatch.setattr("src.guild_queue._PUT_CHUNK", 3)
        sizes: list[int] = []
        ticks_at_push: list[int] = []
        original = store.push_queue_batch
        ticks = 0

        async def spy(entries: Any) -> bool:
            sizes.append(len(entries))
            ticks_at_push.append(ticks)
            # A real Redis round trip yields on the socket read; fakeredis's does not.
            await asyncio.sleep(0)
            return await original(entries)

        store.push_queue_batch = spy

        async def _tick() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0)

        ticker = asyncio.create_task(_tick())
        await asyncio.sleep(0)
        try:
            await gq.put([_qobj(n, mock_author) for n in range(8)], batch=True)
        finally:
            ticker.cancel()
        assert sizes == [3, 3, 2]
        # Strictly rising: the ticker ran between every two chunks, so each was
        # sent only after the one ahead of it came back.
        assert ticks_at_push == sorted(set(ticks_at_push))
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_failed_chunk_stops_the_rest_and_marks_the_mirror(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """What landed is a prefix of the list; the flag makes the next enqueue or
        song start rebuild it rather than append to a list of the wrong shape."""
        calls = 0

        async def fail_second(entries: Any) -> bool:
            del entries
            nonlocal calls
            calls += 1
            return calls != 2

        store.push_queue_batch = fail_second
        await gq.put([_qobj(n, mock_author) for n in range(_PUT_CHUNK * 3)], batch=True)
        assert calls == 2
        assert gq.mirror_dirty

    async def test_non_batch_pushes_per_item(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 2
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_unresolved_items_persist_as_song_entries(
        self, gq: GuildQueue, fake_redis: aioredis.Redis, store: GuildRedisStore
    ) -> None:
        """One shape for every item: a track still waiting to resolve is written
        as a "qobj" entry carrying its term under `ytsearch`."""
        src = unresolved("some song")
        await gq.put([src], batch=True)
        expected = SongQueueEntry.from_queue_object(src).to_redis()
        assert expected.startswith(b'{"type":"qobj"')
        assert b'"ytsearch":"ytsearch:some song"' in expected
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [expected]

    async def test_in_memory_before_redis(
        self, mock_guild: MagicMock, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The in-memory legs are populated for all items before the first
        Redis push (matching the original queue_put ordering)."""
        gq = GuildQueue(mock_guild, store)
        sizes_at_push: list[int] = []
        original = store.push_queue

        async def spy(entry: Any) -> bool:
            sizes_at_push.append(gq.qsize())
            return await original(entry)

        store.push_queue = spy
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        assert sizes_at_push == [2, 2]

    async def test_works_without_redis(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author)])
        assert gq_no_redis.qsize() == 1
        assert len(gq_no_redis.display_items()) == 1


class TestRemoveByOriginSurvivesARestart:
    """A Spotify album expands to N unresolved searches whose `ytsearch` is a
    title this code generated, so the album link survives only on the wire: every
    leg of enqueue → Redis → restart → rehydrate → match has to carry it. Driven
    through real store calls, since each leg passing alone would not prove the
    removal still matches after the trip."""

    async def test_an_album_link_still_removes_its_tracks_after_a_restart(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        mock_guild.get_member.return_value = mock_author
        album = "https://open.spotify.com/album/abc123"
        await gq.put(
            [
                unresolved(f"Track {n}", mock_author, user_input=album)
                for n in range(1, 4)
            ]
            + [_qobj(99, mock_author)],  # queued separately, must survive
            batch=True,
        )

        # The restart: nothing in memory, everything from the mirror, read the
        # way _restore_state reads it.
        restored = GuildQueue(mock_guild, store)
        snapshot = await store.get_playback_snapshot()
        assert snapshot is not None
        assert await restored.restore_entries(snapshot.queue) == 4

        outcome = await remove_by(restored, album)

        assert outcome.positions == [1, 2, 3]
        assert outcome.mode is RemoveMode.ORIGIN
        survivors = restored.display_items()
        assert [queue_object(i).webpage_url for i in survivors] == [
            "https://yt.com/v=99"
        ]

    async def test_a_track_link_takes_one_track_of_a_restored_collection(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        """The whole point of stamping: after a restart, a re-spelled Spotify
        track link still names one track of a queued playlist — the ids have to
        survive the wire, and the collection's other tracks must not go with it."""
        mock_guild.get_member.return_value = mock_author
        playlist = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        track = "4uLU6hMCjMI75M1A2tKUQC"
        await gq.put(
            [
                unresolved(
                    f"Track {n}",
                    mock_author,
                    user_input=playlist,
                    source_id=tid,
                    collection_id="37i9dQZF1DXcBWIGoYBM5M",
                )
                for n, tid in enumerate((track, "1MyxbTuLbPqIqHzYhGWHNz"), start=1)
            ],
            batch=True,
        )

        restored = GuildQueue(mock_guild, store)
        snapshot = await store.get_playback_snapshot()
        assert snapshot is not None
        assert await restored.restore_entries(snapshot.queue) == 2

        outcome = await remove_by(restored, f"spotify:track:{track}")

        assert outcome.mode is RemoveMode.ITEM
        assert outcome.positions == [1]
        assert [i.search for i in restored.display_items()] == ["ytsearch:Track 2"]


class TestSmallSurfacesThatNothingElseCovers:
    """Four behaviours, each one line of production code that fails silently."""

    async def test_get_nowait_raises_queue_empty_on_a_drained_queue(
        self, gq_no_redis: GuildQueue
    ) -> None:
        """The prefetch catches asyncio.QueueEmpty specifically. Raise anything
        else — an IndexError from walking off the deque — and it escapes into the
        background task instead of returning None."""
        with pytest.raises(asyncio.QueueEmpty):
            gq_no_redis.get_nowait()

    async def test_get_nowait_raises_when_everything_is_claimed(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Not just an empty deque: a queue whose every item is in flight has
        nothing left to hand out either."""
        await gq_no_redis.put([_qobj(1, mock_author)])
        await gq_no_redis.get()

        with pytest.raises(asyncio.QueueEmpty):
            gq_no_redis.get_nowait()

    async def test_requeue_front_with_nothing_claimed_leaves_the_tail_alone(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The guard's BEHAVIOUR, not its spelling: a cursor driven negative
        writes the substitute to _items[-1], the TAIL, losing what was there."""
        items = [_qobj(1, mock_author), _qobj(2, mock_author)]
        await gq_no_redis.put(items)

        gq_no_redis.requeue_front(_qobj(99, mock_author))

        assert gq_no_redis._cursor == 0
        assert gq_no_redis.display_items() == items  # tail intact

    async def test_put_front_never_mirrors_an_unpersisted_item(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """A crash-recovered item is on no Redis list, so writing one there gives
        it an entry its dequeue will never LPOP — the mirror ends a permanent
        entry ahead."""
        await gq.put_front([_qobj(1, mock_author, persisted=False)])

        assert gq.display_size() == 1
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == []

    async def test_has_resume_tail_ignores_a_plain_copy_of_the_same_url(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """It answers about resume TAILS. Drop the is_resume test and an ordinary
        second copy of the live song's URL stops the live song being counted,
        which writes a queue_position one too low to play_history."""
        url = "https://yt.com/v=same"
        await gq_no_redis.put(
            [QueueObject(webpage_url=url, title="Plain", requester=mock_author)]
        )
        assert gq_no_redis.has_resume_tail(url) is False

        await gq_no_redis.put(
            [
                QueueObject(
                    webpage_url=url, title="Tail", requester=mock_author, is_resume=True
                )
            ]
        )
        assert gq_no_redis.has_resume_tail(url) is True

    async def test_a_large_removal_from_a_short_queue_rebuilds(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The ratio gate. A rebuild scales with what SURVIVES, so dropping most
        of a short queue is cheaper to rewrite than to LREM one entry at a time."""
        album = "https://open.spotify.com/playlist/big"
        await gq.put(
            [
                QueueObject(
                    webpage_url=f"https://yt.com/v={n}",
                    title=f"T{n}",
                    requester=mock_author,
                    user_input=album,
                )
                for n in range(8)
            ]
            + [_qobj(99, mock_author)]
        )
        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries"):
            original = getattr(store, name)

            def spy(*a: Any, _n: str = name, _o: Any = original, **k: Any) -> Any:
                calls.append(_n)
                return _o(*a, **k)

            setattr(store, name, spy)

        outcome = await remove_by(gq, album)

        assert len(outcome.positions) == 8  # 8 dropped, 1 survivor
        assert calls == ["rebuild_queue"]


class TestReleaseVsFinishFailedDequeue:
    """The distinction the playback loop's error handler turns on. `release()`
    settles the claim in memory alone; only `finish_failed_dequeue` also mirrors
    the dequeue to Redis. A handler using the former drops the item from memory
    and leaves its entry for the next LPOP to retire in place of its own."""

    async def test_release_leaves_the_mirror_alone(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq.get()

        assert gq.try_release() is True

        assert gq.display_size() == 1
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 2

    async def test_finish_failed_dequeue_settles_both(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()

        await gq.finish_failed_dequeue(first, context="test")

        assert gq.display_size() == 1
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 1

    async def test_the_settle_and_the_pop_share_one_mutex_hold(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Both legs under ONE hold, or a bulk mutation lands between them and
        rebuilds the mirror — and the LPOP then retires the head of the NEW list.
        The mutex is what makes the pair atomic; nothing else does."""
        held: list[bool] = []
        original = store.pop_queue

        async def spy() -> bool:
            held.append(gq._mutex.locked())
            return await original()

        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()

        with patch.object(store, "pop_queue", spy):
            await gq.finish_failed_dequeue(first, context="test")

        assert held == [True]

    async def test_a_cleared_claim_does_not_pop_the_song_that_replaced_it(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """-clear during a resolve leaves nothing claimed, and the queue has since
        been refilled. The settle correctly no-ops; an LPOP alongside it would
        retire the NEW head, which this dequeue never owned — losing it from Redis
        alone, so it survives in memory until a restart drops it."""
        claimed = _qobj(1, mock_author)
        await gq.put([claimed])
        await gq.get()

        await gq.clear()
        replacement = _qobj(2, mock_author)
        await gq.put([replacement])

        await gq.finish_failed_dequeue(claimed, context="test")

        assert gq.display_items() == [replacement]
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 1


class TestAFailedDequeueCutShort:
    """finish_failed_dequeue settles memory, then LPOPs. A refused LPOP, a cancel
    during it, or a cancel while it waits for the mutex must each leave the list
    agreeing with memory or marked stale: unmarked and one entry ahead, every
    later LPOP retires the entry before its own and a restart replays a song."""

    async def test_a_refused_lpop_marks_the_list_and_the_next_put_repairs_it(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()

        async def _refused() -> bool:
            return False

        store.pop_queue = _refused
        await gq.finish_failed_dequeue(first, context="test")

        assert gq.mirror_dirty
        assert gq.display_size() == 1
        assert await fake_redis.llen(store.queue_key()) == 2

        del store.pop_queue
        await gq.put([_qobj(3, mock_author)])
        assert not gq.mirror_dirty
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_cancel_during_the_lpop_marks_the_list_stale(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """-play --next cancels the prefetch mid-LPOP. Memory has dropped the song
        and the LPOP may or may not have run, so the front insert that follows
        must rebuild: an LPUSH would land the new song ahead of the ghost."""
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()
        sent = asyncio.Event()

        async def _stalls() -> bool:
            sent.set()
            await asyncio.Event().wait()
            return True

        store.pop_queue = _stalls
        task = asyncio.create_task(gq.finish_failed_dequeue(first, context="test"))
        await sent.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert gq.mirror_dirty
        assert not gq.claim_outstanding()
        assert gq.display_size() == 1
        assert not gq._mutex.locked()

        del store.pop_queue
        await gq.put_front([_qobj(9, mock_author)])
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_cancel_before_the_settle_gives_the_claim_back(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """-remove cancels the prefetch while -play holds the mutex for its put.
        Neither leg has moved, so the claim goes back as a cancelled prefetch's
        does. Left open, nothing settles it until the next commit settles it in
        place of its own song, and each song after that stays queued once played."""
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()

        async with gq._mutex:
            task = asyncio.create_task(gq.finish_failed_dequeue(first, context="test"))
            await asyncio.sleep(0)  # queued on the mutex
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert not gq.claim_outstanding()
        assert not gq.mirror_dirty
        assert not gq._mutex.locked()
        await _assert_mirror_matches(gq, fake_redis, store)
        assert gq.get_nowait() is first

    async def test_a_cancel_before_the_settle_with_nothing_claimed(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """A -clear already retired the claim: nothing to give back, and an empty
        deque has no head to index."""
        await gq.put([_qobj(1, mock_author)])
        await gq.get()
        await gq.clear()

        async with gq._mutex:
            task = asyncio.create_task(gq.finish_failed_dequeue(None, context="test"))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert gq.display_items() == []
        assert not gq.claim_outstanding()

    async def test_a_landed_lpop_leaves_a_stale_list_stale(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The LPOP answers for one entry, not for the list."""
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        await gq.get()
        gq._mirror_dirty = True

        await gq.finish_failed_dequeue(first, context="test")

        assert gq.mirror_dirty


def test_the_lrem_cap_stays_under_the_measured_crossover() -> None:
    """The value, not just the mechanism: every other test here sizes its input
    from the constant, so they move with it and cannot notice it being raised.
    18 is the low end of the measured crossover (see
    docs/ARCHITECTURE.md#queue-operations); past it the pipelined LREMs cost more
    than the rebuild they replace while holding one MULTI/EXEC, which stalls every
    guild rather than the one running -remove."""
    assert _LREM_MAX_ENTRIES <= 18


async def test_a_rebuilding_removal_serializes_only_the_survivors(
    gq: GuildQueue, mock_author: MagicMock
) -> None:
    """Nothing is built for the LREM shortcut until the shortcut is taken.

    The gate needs only a count, so a removal too big for it — one -remove of a
    collection link is routinely hundreds — serializes nothing but the survivors
    the rebuild writes. Building 500 entries measured 2.5ms on the single event
    loop."""
    collection = "https://open.spotify.com/playlist/big"
    drops = [
        QueueObject(
            webpage_url=f"https://yt.com/v=drop{n}",
            title=f"Drop {n}",
            requester=mock_author,
            user_input=collection,
        )
        for n in range(_LREM_MAX_ENTRIES * 4)  # far past the count cap
    ]
    keeps = [_qobj(1000 + n, mock_author) for n in range(3)]
    await gq.put([*keeps, *drops])

    import src.guild_queue as gq_module

    real = gq_module._to_entry
    built: list[Any] = []

    def counting(item: Any) -> Any:
        built.append(item)
        return real(item)

    with patch.object(gq_module, "_to_entry", counting):
        outcome = await remove_by(gq, collection)

    assert len(outcome.removed) == len(drops)
    assert len(built) == len(keeps), (
        f"serialized {len(built)} entries to rebuild {len(keeps)} survivors"
    )


def test_the_lrem_share_keeps_shallow_queues_on_the_rebuild() -> None:
    """The sibling constant, pinned in the other direction.

    `_LREM_MAX_SHARE` keeps a shallow queue rebuilding: below roughly 80 survivors
    a full rewrite is under a millisecond, so the shortcut has nothing to win.
    Lowering it inverts that policy — at 1, a 3-song queue removing 1 takes the
    LREM path — and the tests around it size their input from the constant. A
    floor, since raising it only sends more removals to the rebuild."""
    assert _LREM_MAX_SHARE >= 4


class TestLremFallsBackWhenItCannotBeTrusted:
    """LREM matches on exact serialized bytes and takes the head-most match, so the
    shortcut is refused where the bytes could name the wrong entry — a claimed
    copy's byte-identical twin — and capped where a rebuild is cheaper anyway."""

    async def test_a_claimed_items_twin_is_never_lremed(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """LREM takes the HEAD-most equal element, so with a byte-identical twin it
        would eat the entry awaiting a commit-time LPOP. The queue is long enough
        that both other gates pass and `_claimed_blobs` is the clause deciding.

        Asserted on the store CALLS: an LREM here removes one entry and reports one
        removed, so the short-count fallback cannot catch it and the divergence
        only surfaces at the next commit-time LPOP."""
        first, second = _qobj(1, mock_author), _qobj(1, mock_author)
        middle = [_qobj(n, mock_author) for n in range(2, 7)]
        await gq.put([first, *middle, second])
        await gq.get()  # `first` is claimed and un-removable
        assert SongQueueEntry.from_queue_object(first).to_redis() == (
            SongQueueEntry.from_queue_object(second).to_redis()
        )
        # Both gates pass, so nothing but _claimed_blobs can refuse the shortcut.
        assert 1 <= _LREM_MAX_ENTRIES and 1 * _LREM_MAX_SHARE <= len(middle) + 1

        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries", "delete_queue"):
            original = getattr(store, name)

            def spy(*a: Any, _n: str = name, _o: Any = original, **k: Any) -> Any:
                calls.append(_n)
                return _o(*a, **k)

            setattr(store, name, spy)

        outcome = await remove_by(gq, second.webpage_url)

        assert calls == ["rebuild_queue"], "the LREM would have eaten the claimed twin"
        assert outcome.positions == [7]  # the pending twin, not the claimed one
        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert stored == [
            SongQueueEntry.from_queue_object(item).to_redis()
            for item in [first, *middle]
        ]

    async def test_a_clean_removal_still_takes_the_lrem_path(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The fallback must not swallow the optimisation it guards. Enough
        items that the ratio gate is satisfied: one dropped, the rest survive."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 8)])
        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries", "delete_queue"):
            original = getattr(store, name)

            def spy(*a: Any, _n: str = name, _o: Any = original, **k: Any) -> Any:
                calls.append(_n)
                return _o(*a, **k)

            setattr(store, name, spy)

        await remove_by(gq, "https://yt.com/v=2")

        assert calls == ["remove_queue_entries"]

    async def test_the_absolute_cap_alone_can_force_the_rebuild(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The count cap keeps one guild's -remove from stalling the whole server:
        the LREMs run inside one MULTI/EXEC, and past this many they cost more than
        the rebuild they replace. Sized so the RATIO gate passes and the cap is the
        only clause that can refuse."""
        collection = "https://open.spotify.com/playlist/cap"
        drops = [
            QueueObject(
                webpage_url=f"https://yt.com/v=drop{n}",
                title=f"Drop {n}",
                requester=mock_author,
                user_input=collection,
            )
            for n in range(_LREM_MAX_ENTRIES + 1)
        ]
        # Sized off the drop count, not the cap: the ratio gate is
        # `len(dropped) * _LREM_MAX_SHARE <= survivors`, so the survivors have to
        # cover the drops that exist, or that gate refuses too and the assertion
        # below passes for the wrong clause.
        keeps = [
            _qobj(1000 + n, mock_author) for n in range(len(drops) * _LREM_MAX_SHARE)
        ]
        await gq.put([*keeps, *drops])
        # The ratio gate is satisfied, so the cap is the only clause left to
        # fail. The production expression, character for character.
        assert len(drops) * _LREM_MAX_SHARE <= len(keeps)
        assert len(drops) > _LREM_MAX_ENTRIES

        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries", "delete_queue"):
            original = getattr(store, name)

            def spy(*a: Any, _n: str = name, _o: Any = original, **k: Any) -> Any:
                calls.append(_n)
                return _o(*a, **k)

            setattr(store, name, spy)

        outcome = await remove_by(gq, collection)

        assert len(outcome.removed) == len(drops)
        assert calls == ["rebuild_queue"], (
            f"{len(drops)} LREMs were admitted; the cap is meant to stop that"
        )

    async def test_a_redis_failure_during_lrem_rebuilds(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """@_guild_op turns a Redis error into 0 removed, which is short of what was
        asked for — so it lands on the rebuild rather than reporting success."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 8)])
        calls: list[str] = []

        async def boom(*_a: Any, **_k: Any) -> int:
            calls.append("remove_queue_entries")
            return 0

        original_rebuild = store.rebuild_queue

        async def spy_rebuild(*a: Any, **k: Any) -> bool:
            calls.append("rebuild_queue")
            return await original_rebuild(*a, **k)

        store.remove_queue_entries = boom
        store.rebuild_queue = spy_rebuild

        await remove_by(gq, "https://yt.com/v=2")

        assert calls == ["remove_queue_entries", "rebuild_queue"]

    async def test_the_rebuild_path_does_not_serialize_what_it_drops(
        self, gq: GuildQueue, mock_author: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A removal too big for the shortcut must not pay to encode the entries it
        is about to throw away: the blobs serve the _claimed_blobs guard alone, so
        they belong inside the count/share gate. A collection link routinely drops
        hundreds, all on the single event loop."""
        collection = "https://open.spotify.com/playlist/hoist"
        drops = [
            QueueObject(
                webpage_url=f"https://yt.com/v=drop{n}",
                title=f"Drop {n}",
                requester=mock_author,
                user_input=collection,
            )
            for n in range(_LREM_MAX_ENTRIES + 1)  # one past the cap: rebuild path
        ]
        keeps = [_qobj(2000 + n, mock_author) for n in range(4)]
        await gq.put([*keeps, *drops])

        encoded: list[str] = []
        original = SongQueueEntry.to_redis

        def counting(self: SongQueueEntry) -> bytes:
            encoded.append(self.webpage_url)
            return original(self)

        monkeypatch.setattr(SongQueueEntry, "to_redis", counting)
        outcome = await remove_by(gq, collection)

        assert len(outcome.removed) == len(drops)
        # Only the survivors are written, and each exactly once — the rebuild's
        # own RPUSH encoding and nothing else.
        assert sorted(encoded) == sorted(k.webpage_url for k in keeps), (
            f"{len(encoded)} entries encoded for a rebuild of {len(keeps)}"
        )


class TestClearWhileAClaimIsOutstanding:
    """`clear()` resets the cursor as well as the deque, and the reset is not
    bookkeeping — it is what keeps the two consistent when the loop is mid-song.

    Without it `_cursor` outlives the items it indexed: `qsize()` goes NEGATIVE,
    `empty()` lies, and the next `try_release()` pops an empty deque."""

    async def test_the_cursor_is_reset_with_the_items(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq_no_redis.get()  # the loop is mid-song
        assert gq_no_redis._cursor == 1

        await gq_no_redis.clear()

        assert gq_no_redis._cursor == 0

    async def test_the_counters_stay_sane_after_clearing_mid_song(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq_no_redis.get()

        await gq_no_redis.clear()

        assert gq_no_redis.qsize() == 0  # not -1
        assert gq_no_redis.display_size() == 0
        assert gq_no_redis.empty() is True

    async def test_the_loops_failure_path_no_ops_instead_of_raising(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The loop claims, a -clear lands, and the loop's failure path releases
        into an empty queue. The guard makes that a no-op."""
        await gq_no_redis.put([_qobj(1, mock_author)])
        await gq_no_redis.get()
        await gq_no_redis.clear()

        assert gq_no_redis.try_release() is False

    async def test_a_refused_commit_leaves_nothing_to_settle(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """And the generation check gets there first: the commit refuses across a
        clear(), so the guard is the second line of defence, not the only one."""
        await gq.put([_qobj(1, mock_author)])
        await gq.get()
        generation = gq.generation

        await gq.clear()

        async with gq.commit_dequeue(generation) as committed:
            assert committed is False
        assert gq._cursor == 0


class TestCursorAndWakeDiscipline:
    """Structural rules the type checker cannot express, asserted against the
    source. Both failures are silent at runtime, which is why they are pinned
    here rather than left to review."""

    @staticmethod
    def _source() -> list[str]:
        """Module source with COMMENTS STRIPPED: the guards these tests match on
        are also described in the prose above them, so an unstripped scan could be
        satisfied by a comment alone."""
        import inspect
        import re as _re

        import src.guild_queue as module

        return [
            _re.sub(r"#.*$", "", ln) for ln in inspect.getsource(module).split("\n")
        ]

    def test_only_sync_wake_writes_the_event(self) -> None:
        """`_sync_wake()` derives `_wake` from `_cursor` and `len(_items)`. A
        hand-written set does not degrade when wrong: Event.wait() returns without
        yielding when already set, so get()'s wait loses its suspension point and
        the whole event loop stops."""
        lines = self._source()
        writers = [
            (i + 1, ln.strip())
            for i, ln in enumerate(lines)
            if "_wake.set()" in ln or "_wake.clear()" in ln
        ]
        assert len(writers) == 2, writers

        start = next(i for i, ln in enumerate(lines) if "def _sync_wake" in ln)
        end = next(
            i
            for i, ln in enumerate(lines[start + 1 :], start + 1)
            if ln.startswith("    def ")
        )
        assert all(start < line <= end for line, _ in writers), writers

    def test_every_cursor_decrement_is_guarded(self) -> None:
        """Unguarded, `_cursor -= 1` goes negative (I1) and the write that follows
        lands at `_items[-1]` — the TAIL — instead of the head."""
        lines = self._source()
        for i, ln in enumerate(lines):
            if "_cursor -= 1" not in ln:
                continue
            preceding = "\n".join(lines[max(0, i - 4) : i])
            assert (
                "if self._cursor == 0" in preceding
                or "if self._cursor > 0" in preceding
            ), f"unguarded cursor decrement at line {i + 1}: {ln.strip()}"

    def test_only_the_claim_paths_advance_the_cursor(self) -> None:
        """`_cursor += 1` is a claim. Anywhere else it would hand out an item the
        queue never gave, which reads as a silently skipped song."""
        lines = self._source()
        advances = [i for i, ln in enumerate(lines) if "_cursor += 1" in ln]
        owners = set()
        for i in advances:
            owners.add(
                next(
                    lines[j].strip()
                    for j in range(i, -1, -1)
                    if lines[j].startswith("    def ")
                    or lines[j].startswith("    async def ")
                )
            )
        assert owners == {
            "async def get(self) -> QueueObject:",
            "def get_nowait(self) -> QueueObject:",
        }


class TestRemovePositionContract:
    """`RemoveOutcome.positions` is 1-indexed as the queue embed numbers items, and
    the `-remove` reply prints it. The discriminating case is a removal with an
    item IN FLIGHT: it occupies a position and is never itself removable, so every
    plausible wrong formula gives a different answer for it."""

    async def test_the_second_of_three_with_one_in_flight_is_position_three(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq_no_redis.put(items)
        await gq_no_redis.get()  # items[0] is now in flight, still position 1

        outcome = await remove_by(gq_no_redis, items[2].webpage_url)

        assert outcome.positions == [3]
        assert outcome.removed == [items[2]]

    async def test_positions_match_what_the_queue_embed_shows(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The contract stated as the equality it is: position N is
        display_items()[N-1], in flight or not."""
        items = [_qobj(n, mock_author) for n in range(1, 6)]
        await gq_no_redis.put(items)
        await gq_no_redis.get()
        shown = gq_no_redis.display_items()

        outcome = await remove_by(gq_no_redis, items[3].webpage_url)

        (pos,) = outcome.positions
        assert shown[pos - 1] is items[3]

    async def test_an_in_flight_item_is_never_removed_but_still_counts(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """It is committed to play — stopping it is -skip's job — but it holds
        position 1, which is what shifts every pending position up by one."""
        items = [_qobj(1, mock_author), _qobj(1, mock_author)]
        await gq_no_redis.put(items)
        await gq_no_redis.get()

        outcome = await remove_by(gq_no_redis, items[0].webpage_url)

        assert outcome.positions == [2]  # not [1, 2]
        assert gq_no_redis.display_items() == [items[0]]

    async def test_nothing_matched_leaves_every_leg_untouched(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """No match means no mutation, so no mirror write either — a rebuild that
        changes nothing still costs a round trip."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 4)])
        before = gq.display_items()
        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries", "delete_queue"):
            setattr(store, name, lambda *a, _n=name, **k: calls.append(_n))

        outcome = await remove_by(gq, "https://yt.com/v=nope")

        assert (outcome.positions, outcome.removed, outcome.mode) == ([], [], None)
        assert gq.display_items() == before
        assert calls == []


class TestTheTwoCounters:
    """`qsize()` and `display_size()` mean different sets and are one term apart
    over the same two fields — `len(_items) - _cursor` against `len(_items)` — so
    a swap compiles and type-checks. `display_size()` is the sole input to
    `play_history.queue_position` (MusicPlayer.enqueue_depth), so a swap writes a
    plausible wrong number to Postgres permanently, with no error to notice."""

    async def test_claim_outstanding_follows_the_cursor(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The third view of the same two fields, and the one that survives the
        handoff: between loop() taking a prefetch result out of its slot and
        committing it, this is the only thing that says a song is on its way —
        `_prefetch_task` is already None and `current_song` is not yet set."""
        a = _qobj(1, mock_author)
        await gq.put([a])
        assert gq.claim_outstanding() is False

        claimed = gq.get_nowait()
        assert gq.claim_outstanding() is True

        gq.requeue_front(claimed)
        assert gq.claim_outstanding() is False

    async def test_they_differ_by_exactly_the_in_flight_head(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq_no_redis.put(items)
        assert (gq_no_redis.qsize(), gq_no_redis.display_size()) == (3, 3)

        await gq_no_redis.get()  # claimed, not yet committed

        # The claimed song is gone from pending and still ahead of an arrival.
        assert gq_no_redis.qsize() == 2
        assert gq_no_redis.display_size() == 3

    async def test_a_claim_moves_only_qsize(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Each half of the swap, separately: a claim moves qsize() and only
        qsize(), and the next test pins the other direction."""
        await gq_no_redis.put([_qobj(1, mock_author)])
        before = gq_no_redis.qsize()
        await gq_no_redis.get()
        assert gq_no_redis.qsize() == before - 1

    async def test_a_claim_leaves_display_size_alone(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author)])
        before = gq_no_redis.display_size()
        await gq_no_redis.get()
        assert gq_no_redis.display_size() == before

    async def test_committing_the_claim_settles_both(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Only the commit retires the item from both counts — that is the window
        enqueue_depth's documented over-by-one lives in."""
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq.get()
        assert (gq.qsize(), gq.display_size()) == (1, 2)

        async with gq.commit_dequeue(gq.generation) as committed:
            assert committed is True

        assert (gq.qsize(), gq.display_size()) == (1, 1)

    async def test_empty_tracks_qsize_not_display_size(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """`empty()` is qsize()'s partner and answers about PENDING: a queue whose
        only item is claimed has nothing left to hand out, and the 300s idle
        disconnect keys off exactly that."""
        await gq_no_redis.put([_qobj(1, mock_author)])
        await gq_no_redis.get()

        assert gq_no_redis.empty() is True
        assert gq_no_redis.display_size() == 1


class TestBlockingWait:
    """`get()` parks on `_wake`. Both I3 directions are tested with a BOUND rather
    than an assertion, because neither one raises: a stale-set Event spins `get()`
    with no suspension point until pytest's 120 s deadline, and a stale-clear one
    parks forever. A bounded wait_for turns both into a fast, legible failure."""

    async def test_a_removal_that_empties_the_queue_leaves_get_parked(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """`remove()` takes the only pending item and needs no cursor fix-up, which
        is where a per-method rule would say "nothing to do here". Leave `_wake` set
        and `get()`'s `while` loop has no suspension point — `Event.wait()` returns
        immediately when already set, so the whole event loop stops."""
        item = _qobj(1, mock_author)
        await gq_no_redis.put([item])
        assert gq_no_redis._wake.is_set()

        outcome = await remove_by(gq_no_redis, item.webpage_url)
        assert outcome.positions == [1]

        assert not gq_no_redis._wake.is_set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gq_no_redis.get(), 0.5)

    async def test_a_restore_wakes_a_parked_getter(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The other direction: restore_* appends to an empty queue while the loop
        is parked, so the wake has to be real."""
        getter = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)
        assert not getter.done()

        entry = SongQueueEntry(
            webpage_url="https://yt.com/v=1",
            title="Song 1",
            requester_id=mock_author.id,
        )
        assert await gq_no_redis.restore_entries([entry]) == 1

        item = await asyncio.wait_for(getter, 0.5)
        assert isinstance(item, QueueObject)
        assert item.webpage_url == "https://yt.com/v=1"

    async def test_put_front_wakes_a_parked_getter(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """`-play --now` into an idle player: the loop is parked on an empty queue, and
        put_front has to wake it like put() and restore_entries() do. An unwoken
        getter does not fail — it waits forever on a queue that has an item in
        it."""
        getter = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)
        assert not getter.done()

        qobj = _qobj(1, mock_author)
        assert await gq_no_redis.put_front([qobj]) == [qobj]

        assert await asyncio.wait_for(getter, 0.5) is qobj

    async def test_a_cancelled_getter_leaves_the_cursor_alone(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Cancellation lands in the wait, never mid-claim: there is no await
        between reading _items[_cursor] and returning it. A cancelled parked getter
        must claim nothing, or the item it was woken for is lost."""
        getter = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)
        getter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await getter

        assert gq_no_redis._cursor == 0
        await gq_no_redis.put([_qobj(1, mock_author)])
        assert (await asyncio.wait_for(gq_no_redis.get(), 0.5)) is not None

    async def test_a_woken_then_cancelled_getter_does_not_strand_the_item(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """A wakeup handed to a getter that is cancelled before claiming: the
        `while` re-test is what covers it, since the next getter re-reads the
        condition rather than trusting the wakeup."""
        getter = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)
        await gq_no_redis.put([_qobj(1, mock_author)])  # wakes it, no chance to run
        getter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await getter

        assert gq_no_redis._cursor == 0
        assert (await asyncio.wait_for(gq_no_redis.get(), 0.5)) is not None

    async def test_a_second_waiter_re_parks_instead_of_claiming_thin_air(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Why the wait is a `while` and not an `if`. Event.wait() wakes EVERY
        waiter, so one item can wake two getters; the first claims it and
        _sync_wake() clears, and the second must re-test rather than walk off the
        end of the deque — with an `if` it raises IndexError instead of parking."""
        first = asyncio.create_task(gq_no_redis.get())
        second = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)

        item = _qobj(1, mock_author)
        await gq_no_redis.put([item])

        assert (await asyncio.wait_for(first, 0.5)) is item
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), 0.3)
        assert gq_no_redis._cursor == 1

        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second

    async def test_a_prefetch_can_take_the_item_a_getter_was_woken_for(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The same race with the real second consumer: the prefetch task takes
        items through get_nowait(), which can land between a getter's wakeup and
        its claim."""
        getter = asyncio.create_task(gq_no_redis.get())
        await asyncio.sleep(0)

        await gq_no_redis.put([_qobj(1, mock_author)])
        gq_no_redis.get_nowait()  # the prefetch beats the woken getter to it

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(getter), 0.3)

        getter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await getter

    async def test_randomised_park_and_wake_never_loses_an_item(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """A producer that outpaces and underruns a consumer by turns, so the
        getter both parks and finds work waiting. Every item comes out exactly
        once, in order, and the queue settles empty with _wake clear."""
        import random

        rng = random.Random(20260813)
        total = 60
        items = [_qobj(n, mock_author) for n in range(total)]
        got: list[QueueObject] = []

        async def consume() -> None:
            for _ in range(total):
                item = await gq_no_redis.get()
                assert isinstance(item, QueueObject)
                got.append(item)
                if rng.random() < 0.3:
                    await asyncio.sleep(0)

        consumer = asyncio.create_task(consume())
        sent = 0
        while sent < total:
            n = min(rng.randint(1, 5), total - sent)
            await gq_no_redis.put(items[sent : sent + n])
            sent += n
            for _ in range(rng.randint(0, 3)):
                await asyncio.sleep(0)

        await asyncio.wait_for(consumer, 2.0)
        assert got == items
        assert gq_no_redis.qsize() == 0
        assert not gq_no_redis._wake.is_set()


# ── put_front (interjection) ─────────────────────────────────────────────────


async def _park(store: GuildRedisStore, n: int, requester: Any) -> None:
    """Park song `n` in the state hash, as its start transaction does."""
    entry = SongQueueEntry.from_queue_object(_qobj(n, requester))
    assert await store.set_current_song_state(entry, play_start_epoch=1000.0)


async def _parked(store: GuildRedisStore) -> str | None:
    state = await store.get_guild_state()
    assert state is not None
    return state.current_song.title if state.current_song is not None else None


class TestPutFront:
    @pytest.mark.parametrize("write", ["lpush", "rebuild"])
    async def test_unpark_deletes_the_park_with_either_write(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock, write: str
    ) -> None:
        """An in-flight head sends the insert down the rebuild path; the park
        rides whichever write carries the tail."""
        await gq.put([_qobj(1, mock_author)])
        if write == "rebuild":
            gq.get_nowait()
        await _park(store, 9, mock_author)

        await gq.put_front([_qobj(10, mock_author)], unpark=True)

        assert await _parked(store) is None

    async def test_without_unpark_the_park_stays(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        await _park(store, 9, mock_author)
        await gq.put_front([_qobj(10, mock_author)])
        assert await _parked(store) == "Song 9"

    async def test_unpark_with_nothing_persisted_leaves_the_park(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """No entry reaches Redis, so no tail does: the park is still the song's
        only record there."""
        await _park(store, 9, mock_author)
        await gq.put_front([_qobj(10, mock_author, persisted=False)], unpark=True)
        assert await _parked(store) == "Song 9"

    async def test_front_inserts_on_all_three_legs(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        b, c = _qobj(2, mock_author), _qobj(3, mock_author)
        await gq.put([b, c])
        x, r = _qobj(10, mock_author), _qobj(11, mock_author)
        await gq.put_front([x, r])

        assert gq.display_items() == [x, r, b, c]
        # Pending leg dequeues in the same order.
        assert [gq.get_nowait() for _ in range(4)] == [x, r, b, c]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [
            SongQueueEntry.from_queue_object(i).to_redis() for i in (x, r, b, c)
        ]

    async def test_empty_items_is_noop(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.put_front([])
        assert gq.qsize() == 1
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_in_flight_head_stays_ahead_and_redis_rebuilt(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """A dequeued-but-uncommitted head (completed prefetch) must keep its
        place ahead of the inserted items on display and Redis — its
        commit-time LPOP retires ITS entry, not the new front item."""
        a, b = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([a, b])
        assert gq.get_nowait() is a  # prefetch-style dequeue; display untouched

        x = _qobj(10, mock_author)
        await gq.put_front([x])

        assert gq.display_items() == [a, x, b]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [
            SongQueueEntry.from_queue_object(i).to_redis() for i in (a, x, b)
        ]
        # Pending resumes at the inserted item (a is still held by the "prefetch").
        assert [gq.get_nowait() for _ in range(2)] == [x, b]

    async def test_multiple_items_keep_order_behind_an_in_flight_head(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """The interjection pair (song + resume tail) landing behind an in-flight
        head — both head-insert legs reverse what they insert, so this is where an
        inverted pair would show up."""
        a, b = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([a, b])
        assert gq.get_nowait() is a  # prefetch-style dequeue; display untouched

        x, r = _qobj(10, mock_author), _qobj(11, mock_author)
        await gq.put_front([x, r])

        assert gq.display_items() == [a, x, r, b]
        assert [gq.get_nowait() for _ in range(3)] == [x, r, b]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [
            SongQueueEntry.from_queue_object(i).to_redis() for i in (a, x, r, b)
        ]

    async def test_unpersisted_head_excluded_from_redis(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """A crash-recovered head (persisted=False) sits in front on the
        in-memory legs; LPUSHed items must land at the REDIS head without it."""
        crashed = _qobj(1, mock_author, persisted=False)
        b = _qobj(2, mock_author)
        await gq.put([crashed, b])
        # restore_crashed() puts the crashed head on the in-memory legs only;
        # rebuild the Redis leg to mirror that state (put() above wrote both).
        await fake_redis.delete(store.queue_key())
        await store.push_queue(SongQueueEntry.from_queue_object(b))

        x = _qobj(10, mock_author)
        await gq.put_front([x])

        assert gq.display_items() == [x, crashed, b]
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert redis_items == [
            SongQueueEntry.from_queue_object(i).to_redis() for i in (x, b)
        ]

    async def test_claims_balance_and_over_release_is_refused(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.put_front([_qobj(2, mock_author)])

        while gq.qsize():
            gq.get_nowait()

        # Two claims outstanding, and settling exactly two settles them all.
        assert gq._cursor == 2
        assert gq.try_release() is True
        assert gq.try_release() is True
        # A third release would drive _cursor negative AND eat a pending item,
        # so it no-ops and says so.
        assert gq.try_release() is False
        assert gq._cursor == 0

    async def test_works_without_redis(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author)])
        await gq_no_redis.put_front([_qobj(2, mock_author)])
        assert [queue_object(i).title for i in gq_no_redis.display_items()] == [
            "Song 2",
            "Song 1",
        ]


# ── clear ─────────────────────────────────────────────────────────────────────


class TestClear:
    async def test_drains_all_three_legs(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        items = [_qobj(1, mock_author), _qobj(2, mock_author)]
        await gq.put(items)
        # Claim one FIRST. Without this the cursor is already 0 and the assertion
        # below holds whatever clear() does to it — which is what made the older
        # version of this test pass against a clear() that reset nothing.
        await gq.get()
        cleared = await gq.clear()
        assert cleared == items  # the claimed prefix comes back too
        assert gq.qsize() == 0
        assert gq._cursor == 0
        assert gq.display_items() == []
        assert await fake_redis.exists(store.queue_key()) == 0

    async def test_bumps_the_generation_so_an_in_flight_dequeue_is_refused(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """A captured generation names the queue an item came from, so a claim
        taken before a clear() is refused even when a refill has been claimed
        since and the cursor alone would let the commit through.

        The refill is claimed on purpose: with nothing claimed the cursor reset
        refuses by itself, and this test would pass with the generation check
        deleted. A read-and-reset flag beside it cannot do this job: a consumer
        that reads it before the clear lands reads it a whole song late."""
        await gq.put([_qobj(1, mock_author)])
        captured = gq.generation
        await gq.get()
        await gq.clear()
        assert gq.generation != captured
        # -play refills and a prefetch claims the refill before the stale commit.
        await gq.put([_qobj(2, mock_author)])
        fresh = gq.generation
        await gq.get()
        assert gq._cursor == 1
        async with gq.commit_dequeue(captured) as committed:
            assert committed is False
        assert gq._cursor == 1  # the refused commit released nothing
        # The claim taken AFTER the clear carries the new value and commits.
        async with gq.commit_dequeue(fresh) as committed:
            assert committed is True
        assert gq._cursor == 0

    async def test_clear_leaves_nothing_pending_to_wake_on(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """I3 after a clear(): _wake is set iff something is pending, and nothing
        is. Left set, get()'s wait loop returns without yielding, and the event
        loop stops ticking — so the flag is asserted first, since a bounded get()
        under that defect never reaches its deadline."""
        await gq.put([_qobj(1, mock_author)])
        assert gq._wake.is_set()
        await gq.clear()
        assert not gq._wake.is_set()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await gq.get()

    async def test_clear_settles_an_outstanding_claim(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """clear() resets the cursor alongside the deque, which is what settles a
        claim the loop is still holding — the loop's commit then refuses on the
        generation and releases nothing."""
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq.get()
        assert gq._cursor == 1

        await gq.clear()

        assert gq._cursor == 0  # the outstanding claim went with the deque

    async def test_mixed_item_types_all_come_back(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """clear() returns BOTH kinds, and its caller depends on that: the loop
        flushes the returned items to history (_flush_played) and renders their
        names, so an unresolved Spotify-playlist track dropped here loses a
        play_history row with no error."""
        song = _qobj(1, mock_author)
        search = unresolved("Artist - Song", mock_author)
        await gq.put([song, search])

        cleared = await gq.clear()

        assert cleared == [song, search]
        assert [i.unresolved for i in cleared] == [False, True]

    async def test_empty_queue_clear_returns_empty(self, gq: GuildQueue) -> None:
        assert await gq.clear() == []

    async def test_in_flight_head_is_among_the_returned_items(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The return value is the DISPLAY leg, which still holds a dequeued-but-
        uncommitted head. Callers flushing played songs out of it depend on that:
        the loop discards such a head silently when its commit fails, so if clear()
        omitted it the play would be recorded by nobody."""
        a, b = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([a, b])
        assert gq.get_nowait() is a  # pending popped, display keeps it

        assert await gq.clear() == [a, b]

    async def test_works_without_redis(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author)])
        cleared = await gq_no_redis.clear()
        assert len(cleared) == 1
        assert gq_no_redis.qsize() == 0


# ── shuffle ───────────────────────────────────────────────────────────────────


class TestShuffle:
    async def test_too_few_songs_leaves_everything_untouched(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        items = [_qobj(1, mock_author), _qobj(2, mock_author), _qobj(3, mock_author)]
        await gq.put(items)
        before = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert await gq.shuffle() is ShuffleOutcome.TOO_FEW_SONGS
        assert gq.display_items() == items
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == before

    async def test_a_claimed_head_counts_toward_the_threshold(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """-queue and -debug both render display_size(), so counting pending alone
        refuses "at least 4" to a user looking at exactly four songs — which is
        every mid-song -shuffle, since the loop or a prefetch holds one claim."""
        items = [_qobj(n, mock_author) for n in range(1, 5)]
        await gq.put(items)
        await gq.get()

        assert gq.display_size() == 4
        assert gq.qsize() == 3
        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

    async def test_shuffle_preserves_item_set(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 6)]
        await gq.put(items)
        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED
        # QueueObject is unhashable — compare identity multisets, not sets.
        assert sorted(id(i) for i in gq.display_items()) == sorted(id(i) for i in items)
        assert gq.qsize() == 5
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_persisted_false_item_excluded_from_redis_rebuild(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        crashed = _qobj(99, mock_author, persisted=False)
        # Inject the crashed item the way restore does: in-memory only.
        seed_queue(gq, crashed)
        await gq.put([_qobj(n, mock_author) for n in range(1, 5)])

        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        urls = {
            e.webpage_url
            for e in (parse_queue_entry(i) for i in redis_items)
            if isinstance(e, SongQueueEntry)
        }
        assert "https://yt.com/v=99" not in urls
        assert len(redis_items) == 4
        # ...but it is still in the in-memory legs.
        assert crashed in gq.display_items()

    async def test_shuffle_replaces_rather_than_appends(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(n, mock_author) for n in range(1, 6)])
        await gq.shuffle()
        # The rebuild replaces, never appends: five items still, not ten, and
        # nothing was claimed along the way.
        assert gq.display_size() == 5
        assert gq.qsize() == 5
        assert gq._cursor == 0

    async def test_works_without_redis(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(n, mock_author) for n in range(1, 6)])
        assert await gq_no_redis.shuffle() is ShuffleOutcome.SHUFFLED
        assert gq_no_redis.qsize() == 5


# ── remove ────────────────────────────────────────────────────────────────────


class TestRemoveMatcher:
    """`remove_matcher` — the fold and the empty guard, tested without a queue.
    Which tier each needle reaches is TestRemoveTiers."""

    def _song(self, url: str, origin: str | None) -> QueueObject:
        return QueueObject(
            webpage_url=url, title="Song", requester=MagicMock(), user_input=origin
        )

    def test_an_empty_needle_matches_nothing(self) -> None:
        """An unresolved search carries url=None, which the resolved leg reads as
        "" — so an empty needle compares equal to it and `-remove` takes out every
        lazily-queued Spotify track in the guild."""
        match = remove_matcher("")
        assert match.tier_of(unresolved("a song")) is None
        assert match.tier_of(self._song("https://yt.com/v=1", "")) is None
        assert match.tier_of(self._song("", None)) is None

    def test_resolved_url_still_matches(self) -> None:
        item = self._song("https://yt.com/v=1", "some search")
        assert remove_matcher("https://yt.com/v=1").tier_of(item) is RemoveMode.ITEM

    def test_the_search_text_matches(self) -> None:
        item = self._song("https://yt.com/v=1", "never gonna give you up")
        match = remove_matcher("never gonna give you up")
        assert match.tier_of(item) is RemoveMode.ORIGIN

    def test_search_text_is_case_and_space_insensitive(self) -> None:
        """Retyping a search rather than pasting it is the normal way to use this,
        so folding is what makes it usable at all."""
        item = self._song("https://yt.com/v=1", "Never  Gonna Give You Up")
        assert (
            remove_matcher(" never gonna give you up ").tier_of(item)
            is RemoveMode.ORIGIN
        )

    def test_links_keep_their_case(self) -> None:
        """A Spotify id is case-sensitive base62, so folding a link would let one
        album's id match another's. Text still folds; links must not."""
        item = self._song("https://yt.com/v=1", "https://open.spotify.com/album/AbC")
        assert (
            remove_matcher("https://open.spotify.com/album/abc").tier_of(item) is None
        )
        assert (
            remove_matcher("https://open.spotify.com/album/AbC").tier_of(item)
            is RemoveMode.ORIGIN
        )

    def test_a_spotify_uri_keeps_its_case(self) -> None:
        """`-play spotify:track:<id>` queues that track, so its origin is a link
        and the id in it is case-sensitive base62 like any other."""
        item = self._song("https://yt.com/v=1", "spotify:track:4uLU6hMCjMI75M1A2tKUQC")
        assert (
            remove_matcher("spotify:track:4ulu6hmcjmi75m1a2tkuqc").tier_of(item) is None
        )

    def test_a_wrapped_link_keeps_its_case(self) -> None:
        """-play takes a link inside Discord's markup and the wrapper is still on
        the origin, so the needle has to be unwrapped before the link test — or a
        video id folds and two that differ only in case become one."""
        item = self._song("https://yt.com/v=1", "||https://youtu.be/aBcDeFgHiJk||")
        assert remove_matcher("||https://youtu.be/AbCdEfGhIjK||").tier_of(item) is None
        assert (
            remove_matcher("https://youtu.be/aBcDeFgHiJk").tier_of(item)
            is RemoveMode.ORIGIN
        )

    def test_an_unresolved_item_matches_on_the_page_the_walk_named(self) -> None:
        """A Spotify walk names the track's own page before the search resolves,
        and that is the link the queue card shows — so the resolved leg has to
        accept it, ahead of the collection link the item also carries."""
        item = unresolved(
            "Track One",
            user_input="https://open.spotify.com/album/xyz",
            webpage_url="https://open.spotify.com/track/abc",
        )
        assert (
            remove_matcher("https://open.spotify.com/track/abc").tier_of(item)
            is RemoveMode.ITEM
        )

    def test_unresolved_search_entry_matches_on_its_origin(self) -> None:
        """A Spotify-playlist track has no resolved URL yet — the origin is the
        only thing it can be matched by, and the only place that link is."""
        album = "https://open.spotify.com/album/xyz"
        item = unresolved("Track One", user_input=album)
        assert remove_matcher(album).tier_of(item) is RemoveMode.ORIGIN

    def test_no_origin_recorded_never_matches_by_origin(self) -> None:
        """A pre-feature queue entry rehydrates with user_input=None, which must
        not collide with anything — least of all an empty argument."""
        item = self._song("https://yt.com/v=1", None)
        assert remove_matcher("").tier_of(item) is None

    def test_unrelated_needle_matches_nothing(self) -> None:
        item = self._song("https://yt.com/v=1", "some search")
        assert remove_matcher("something else").tier_of(item) is None


class TestAngleBracketedLinks:
    """Discord wraps a link in <> when a user suppresses its embed, so
    `-remove <https://youtu.be/x>` is an ordinary thing to paste back. Both legs
    have to see the stripping: an entry queued through a playlist expansion
    carries the collection link as its origin, not the track URL."""

    def test_the_resolved_leg_sees_through_the_brackets(
        self, mock_author: MagicMock
    ) -> None:
        item = _qobj(1, mock_author)  # user_input is None: origin cannot match
        assert item.user_input is None
        match = remove_matcher(f"<{item.webpage_url}>")
        assert match.tier_of(item) is RemoveMode.ITEM

    def test_a_bare_link_still_matches(self, mock_author: MagicMock) -> None:
        item = _qobj(1, mock_author)
        assert remove_matcher(item.webpage_url).tier_of(item) is RemoveMode.ITEM


_VIDEO = "dQw4w9WgXcQ"
_LIST = "PLtest1234567"
_TRACK = "4uLU6hMCjMI75M1A2tKUQC"


def _asked(link: str, *, plays: str = "", requester: Any = None) -> QueueObject:
    """A queued item as the enqueue path stamps it: the ids of the parse of what
    was typed, and the URL the resolve returned (`plays`, else the link itself)."""
    source = parse_input(link)
    return QueueObject(
        webpage_url=plays or link,
        title="Song",
        requester=requester if requester is not None else MagicMock(),
        user_input=link,
        source_id=source.source_id,
        collection_id=source.collection_id,
    )


def _track_of(collection: str, video: str, *, requester: Any = None) -> QueueObject:
    """One track of a collection `-play` expanded: the collection's id, its own
    video id read off the canonical URL the walk returned, and the pasted link as
    the origin every track carries."""
    url = f"https://www.youtube.com/watch?v={video}"
    return QueueObject(
        webpage_url=url,
        title=f"Track {video}",
        requester=requester if requester is not None else MagicMock(),
        user_input=collection,
        source_id=played_id_of(url),
        collection_id=parse_input(collection).collection_id,
    )


class TestRemoveTiers:
    """A link removes the NARROWEST thing it names. Every candidate is scored,
    the best tier any of them reached is the removal's, and nothing below it
    fires — see docs/ARCHITECTURE.md#remove-matching."""

    _PLAYLIST = f"https://www.youtube.com/playlist?list={_LIST}"

    @pytest.mark.parametrize(
        "needle",
        [
            f"https://youtu.be/{_VIDEO}?si=BBBB",
            f"https://m.youtube.com/watch?v={_VIDEO}&t=30",
            f"https://www.youtube.com/shorts/{_VIDEO}",
            f"https://music.youtube.com/watch?v={_VIDEO}",
            f"<https://www.youtube.com/watch?v={_VIDEO}&pp=xyz>",
        ],
        ids=["short", "mobile", "shorts", "music", "wrapped-tracking"],
    )
    def test_a_song_reaches_every_spelling_of_its_own_link(self, needle: str) -> None:
        """One video id, many links that name it. Matching literally, as this
        used to, means every re-spelling misses the song it names."""
        item = _asked(f"https://youtu.be/{_VIDEO}?si=AAAA")
        assert remove_matcher(needle).tier_of(item) is RemoveMode.ITEM

    @pytest.mark.parametrize(
        "needle",
        [
            f"||https://youtu.be/{_VIDEO}||",
            f"`https://youtu.be/{_VIDEO}`",
            f"[the song](https://youtu.be/{_VIDEO})",
        ],
        ids=["spoiler", "code-span", "masked"],
    )
    def test_a_link_inside_discords_markup_still_names_its_song(
        self, needle: str
    ) -> None:
        """A pasted link arrives wrapped when its embed is suppressed, spoilered
        or masked. The needle is unwrapped before it is parsed, or the ids come
        from a token that is not the link."""
        item = _asked(f"https://www.youtube.com/watch?v={_VIDEO}")
        assert remove_matcher(needle).tier_of(item) is RemoveMode.ITEM

    @pytest.mark.parametrize(
        "needle",
        [
            f"spotify:track:{_TRACK}",
            f"https://open.spotify.com/intl-de/track/{_TRACK}",
            f"https://open.spotify.com/track/{_TRACK}",
        ],
        ids=["uri", "localized", "plain"],
    )
    def test_a_spotify_track_reaches_the_song_it_resolved_to(self, needle: str) -> None:
        """The queued item plays a YouTube URL; what was ASKED for is the Spotify
        track, and only the stamped id can still say so."""
        item = _asked(
            f"https://open.spotify.com/track/{_TRACK}?si=a",
            plays=f"https://www.youtube.com/watch?v={_VIDEO}",
        )
        assert remove_matcher(needle).tier_of(item) is RemoveMode.ITEM

    def test_the_link_a_listing_shows_reaches_a_spotify_ask(self) -> None:
        """What `-queue` renders is the resolved YouTube link, so it has to work
        too: `played_id` reads it off the item rather than from a stamp."""
        item = _asked(
            f"https://open.spotify.com/track/{_TRACK}",
            plays=f"https://www.youtube.com/watch?v={_VIDEO}",
        )
        needle = remove_matcher(f"https://www.youtube.com/watch?v={_VIDEO}")
        assert needle.tier_of(item) is RemoveMode.ITEM

    def test_a_soundcloud_permalink_reaches_a_short_link_ask(self) -> None:
        """`on.soundcloud.com` is not the SoundCloud route, so the ask stamps the
        short path — and the permalink the listing shows matches on what it
        plays."""
        item = _asked(
            "https://on.soundcloud.com/abc123",
            plays="https://soundcloud.com/artist/track",
        )
        needle = remove_matcher("https://soundcloud.com/artist/track")
        assert needle.tier_of(item) is RemoveMode.ITEM

    def test_a_site_whose_canonical_link_differs_matches_it_literally(self) -> None:
        """A site with no id format of its own: neither stamp nor `played_id`
        helps, and the link `-queue` shows is the one thing that still matches."""
        item = _asked(
            "https://vm.tiktok.com/ZMabc/",
            plays="https://www.tiktok.com/@user/video/12345",
        )
        needle = remove_matcher("https://www.tiktok.com/@user/video/12345")
        assert needle.tier_of(item) is RemoveMode.ITEM

    async def test_a_song_link_from_a_playlist_takes_only_that_track(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """What YouTube's playlist panel copies. It used to match nothing; it must
        never match the playlist either."""
        tracks = [
            _track_of(self._PLAYLIST, v) for v in ("aaaaaaaaaaa", _VIDEO, "ccccccccccc")
        ]
        await gq.put(tracks)

        outcome = await remove_by(
            gq, f"https://www.youtube.com/watch?v={_VIDEO}&list={_LIST}&index=2"
        )

        assert outcome.mode is RemoveMode.ITEM_IN_COLLECTION
        assert outcome.removed == [tracks[1]]
        assert outcome.collection_left == 2

    async def test_a_playlist_link_takes_every_track_it_queued(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Across pastes: two people's copies of one playlist share its id, and
        the collection link names the collection, not a paste."""
        mine = [_track_of(self._PLAYLIST, v) for v in ("aaaaaaaaaaa", "bbbbbbbbbbb")]
        theirs = [_track_of(f"{self._PLAYLIST}&si=q", "ccccccccccc")]
        await gq.put(mine + theirs)

        outcome = await remove_by(gq, f"https://www.youtube.com/watch?list={_LIST}")

        assert outcome.mode is RemoveMode.COLLECTION
        assert len(outcome.removed) == 3

    async def test_the_exact_link_takes_that_paste_alone(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The undo the bot prints. ORIGIN outranks COLLECTION, so the link one
        person pasted cannot take out another person's copy of the same
        playlist."""
        pasted = f"{self._PLAYLIST}&si=mine"
        mine = [_track_of(pasted, v) for v in ("aaaaaaaaaaa", "bbbbbbbbbbb")]
        theirs = [_track_of(self._PLAYLIST, "ccccccccccc")]
        await gq.put(mine + theirs)

        outcome = await remove_by(gq, pasted)

        assert outcome.mode is RemoveMode.ORIGIN
        assert outcome.removed == mine

    async def test_a_song_link_never_falls_through_to_the_collection(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The mutation this kills: letting ITEM_IN_COLLECTION fall through means
        a link copied out of a playlist panel empties the playlist."""
        tracks = [_track_of(self._PLAYLIST, v) for v in ("aaaaaaaaaaa", "bbbbbbbbbbb")]
        await gq.put(tracks)

        # A video that is not queued, named inside the playlist that is.
        outcome = await remove_by(
            gq, f"https://www.youtube.com/watch?v={_VIDEO}&list={_LIST}"
        )

        assert outcome.removed == []
        assert gq.display_items() == tracks

    async def test_an_other_route_link_names_a_song_and_no_collection(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """`music.youtube.com` queues one song however its query is spelled, so
        its `list=` is not a collection anyone queued — the link reaches every
        copy of the VIDEO, and none of the playlist's other tracks."""
        mine = _asked(f"https://music.youtube.com/watch?v={_VIDEO}&list={_LIST}")
        theirs = [_track_of(self._PLAYLIST, v) for v in (_VIDEO, "bbbbbbbbbbb")]
        await gq.put([mine] + theirs)

        outcome = await remove_by(
            gq, f"https://music.youtube.com/watch?v={_VIDEO}&list={_LIST}&si=2"
        )

        assert outcome.mode is RemoveMode.ITEM
        assert outcome.removed == [mine, theirs[0]]

    async def test_a_claimed_song_holds_a_weaker_tier_back(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The claimed head is scored and never removed. Without it in the score,
        a song link removes a separately queued copy while the playlist track it
        names is the one starting."""
        head = _track_of(self._PLAYLIST, _VIDEO)
        standalone = _asked(f"https://youtu.be/{_VIDEO}")
        await gq.put([head, standalone])
        assert await gq.get() is head  # claims it

        needle = remove_matcher(
            f"https://www.youtube.com/watch?v={_VIDEO}&list={_LIST}"
        )
        assert gq.best_tier(needle) is RemoveMode.ITEM_IN_COLLECTION

        outcome = await gq.remove(needle, RemoveMode.ITEM_IN_COLLECTION)

        assert outcome.removed == []
        assert outcome.blocked == "claimed"
        assert gq.display_items() == [head, standalone]

    @pytest.mark.parametrize(
        "needle_of",
        [
            lambda item: item.webpage_url,
            lambda item: f"https://youtu.be/{_VIDEO}?si=q",
        ],
        ids=["the-link-a-listing-shows", "another-spelling-of-it"],
    )
    async def test_an_unstamped_entry_still_matches_what_it_plays(
        self, gq: GuildQueue, mock_author: MagicMock, needle_of: Any
    ) -> None:
        """An entry queued before the ids existed carries neither, so ITEM's
        `played_id` and literal legs are all it has. Dropping either leaves those
        entries unremovable until the guild's queue turns over."""
        item = QueueObject(
            webpage_url=f"https://www.youtube.com/watch?v={_VIDEO}",
            title="Song",
            requester=mock_author,
        )
        await gq.put([item])

        outcome = await remove_by(gq, needle_of(item))

        assert outcome.mode is RemoveMode.ITEM
        assert outcome.removed == [item]

    async def test_an_unstamped_collection_track_answers_its_pasted_link(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """No `collection_id` to match, so the paste itself is the only thing that
        takes the whole collection out — which is what it did before the ids."""
        tracks = [
            QueueObject(
                webpage_url=f"https://www.youtube.com/watch?v={v}",
                title="T",
                requester=mock_author,
                user_input=self._PLAYLIST,
            )
            for v in ("aaaaaaaaaaa", "bbbbbbbbbbb")
        ]
        await gq.put(tracks)

        assert (await remove_by(gq, f"{self._PLAYLIST}&si=x")).removed == []
        outcome = await remove_by(gq, self._PLAYLIST)
        assert (outcome.mode, outcome.removed) == (RemoveMode.ORIGIN, tracks)

    def test_two_unstamped_items_do_not_share_an_empty_id(self) -> None:
        """The mutation this kills: dropping the empty-id guard makes every
        unstamped item match every other one, and one removal empties the
        queue."""
        bare = QueueObject(webpage_url="", title="Song", requester=MagicMock())
        for needle in ("", f"https://youtu.be/{_VIDEO}", "some search"):
            assert remove_matcher(needle).tier_of(bare) is None

    def test_a_link_that_names_nothing_reaches_origin_and_the_literal_link(
        self,
    ) -> None:
        """A channel page or a search-results link parses as a link and names no
        item, so it has only what the user typed and the URL a listing shows."""
        channel = "https://www.youtube.com/@artist"
        item = _asked(channel, plays=f"https://www.youtube.com/watch?v={_VIDEO}")
        assert remove_matcher(channel).tier_of(item) is RemoveMode.ORIGIN
        assert remove_matcher(item.webpage_url).tier_of(item) is RemoveMode.ITEM
        assert remove_matcher(f"{channel}/videos").tier_of(item) is None

    def test_a_partial_search_matches_nothing(self) -> None:
        """Today's rule, unchanged: text is the whole ask or it is nothing."""
        item = _asked("never gonna give you up")
        assert remove_matcher("never gonna").tier_of(item) is None
        assert remove_matcher("NEVER  GONNA give you up").tier_of(item) is (
            RemoveMode.ORIGIN
        )

    @pytest.mark.parametrize(
        "needle, expected",
        [
            (
                f"https://open.spotify.com/playlist/{_TRACK}?si=q",
                RemoveMode.COLLECTION,
            ),
            (f"https://open.spotify.com/track/{_TRACK}", None),
        ],
        ids=["the-collection", "a-track-of-it-not-queued"],
    )
    async def test_a_lazy_spotify_track_answers_its_collection(
        self,
        gq: GuildQueue,
        mock_author: MagicMock,
        needle: str,
        expected: RemoveMode | None,
    ) -> None:
        """A track still waiting to resolve has no URL at all. Its collection id
        is what a re-spelled collection link can still reach it by — the exact
        paste would have matched at ORIGIN without any of this."""
        track = unresolved(
            "Track One",
            mock_author,
            user_input=f"https://open.spotify.com/playlist/{_TRACK}",
            collection_id=_TRACK,
        )
        await gq.put([track])

        outcome = await remove_by(gq, needle)

        assert outcome.mode is expected
        assert outcome.removed == ([track] if expected is not None else [])

    async def test_a_spotify_track_link_takes_one_track_out_of_its_album(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The shape the walk actually builds: `_searches_for` stamps every track
        with the id off its own row's link and the album's id beside it, so a track
        link takes that one track and leaves the album. The ids are the only thing
        that can reach these — a Spotify track link shares nothing with the YouTube
        URL the track will resolve to, and the track has not resolved yet.

        ITEM, not ITEM_IN_COLLECTION: that tier is for a needle naming an item AND
        a list, which only a `watch?v=…&list=…` link does. A Spotify link names one
        or the other, so `SpotifySource`'s two ids are mutually exclusive."""
        album = "https://open.spotify.com/album/6WgSCcRfaXuBVfM2TpV0Kl"
        tracks = []
        for n in range(1, 4):
            # webpage_url is the walk's own row link, which is what the listing
            # points at and what `-remove` accepts until the search resolves.
            track = unresolved(
                f"Track {n}",
                mock_author,
                webpage_url=f"https://open.spotify.com/track/sp{n}",
                user_input=album,
                source_id=f"sp{n}",
                collection_id="6WgSCcRfaXuBVfM2TpV0Kl",
            )
            tracks.append(track)
        await gq.put(tracks)

        outcome = await remove_by(gq, "https://open.spotify.com/track/sp2?si=abc")

        assert outcome.mode is RemoveMode.ITEM
        assert outcome.removed == [tracks[1]]
        assert outcome.positions == [2]
        assert gq.display_items() == [tracks[0], tracks[2]]

    async def test_the_album_link_takes_every_track_it_queued(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The other half of the same shape, spelled differently from the paste so
        ORIGIN cannot answer it: the album's own id reaches every track stamped
        with it."""
        album_id = "6WgSCcRfaXuBVfM2TpV0Kl"
        tracks = []
        for n in range(1, 4):
            track = unresolved(
                f"Track {n}",
                mock_author,
                webpage_url=f"https://open.spotify.com/track/sp{n}",
                user_input=f"https://open.spotify.com/album/{album_id}",
                source_id=f"sp{n}",
                collection_id=album_id,
            )
            tracks.append(track)
        await gq.put(tracks)

        outcome = await remove_by(
            gq, f"https://open.spotify.com/intl-de/album/{album_id}?si=xyz"
        )

        assert outcome.mode is RemoveMode.COLLECTION
        assert outcome.removed == tracks
        assert gq.display_items() == []


class TestSplitRemoveArgs:
    """The argument grammar, beside the matcher it feeds. `-play`'s equivalent is
    tested in test_play_placement.py for the same reason."""

    @pytest.mark.parametrize(
        ("argument", "expected"),
        [
            ("--pos 3", RemoveArgs(positions=(3,))),
            ("--pos 3 5 7", RemoveArgs(positions=(3, 5, 7))),
            ("--POS 3", RemoveArgs(positions=(3,))),
            ("--pos 3 3 5", RemoveArgs(positions=(3, 5))),
            # The form every reply prints positions in, copied back.
            ("--pos #3, #5", RemoveArgs(positions=(3, 5))),
            ("--pos #3,#5", RemoveArgs(positions=(3, 5))),
            ("--pos #3", RemoveArgs(positions=(3,))),
            ("--pos ##3", RemoveArgs(positions=())),
            ("--pos #", RemoveArgs(positions=())),
            ("--pos 3#", RemoveArgs(positions=())),
            ("  --pos   03  ", RemoveArgs(positions=(3,))),
            ("--pos", RemoveArgs(positions=())),
            ("--pos 0", RemoveArgs(positions=())),
            ("--pos 3 x", RemoveArgs(positions=())),
            ("--pos -1", RemoveArgs(positions=())),
            # str.isdigit() accepts it; int() does not.
            ("--pos ²", RemoveArgs(positions=())),
            # int() refuses a digit string past 4,300 characters.
            ("--pos " + "9" * 5000, RemoveArgs(positions=())),
            ("-pos 3", RemoveArgs(dash_typo="--pos")),
            ("—pos 3", RemoveArgs(dash_typo="--pos")),
            ("never gonna give you up", RemoveArgs()),
            ("3", RemoveArgs()),
            ("song --pos 3", RemoveArgs()),
        ],
    )
    def test_reads_the_leading_flag_only(
        self, argument: str, expected: RemoveArgs
    ) -> None:
        assert split_remove_args(argument) == expected


class TestTheTierAnInflightAskReaches:
    """A `-play` still being looked up is scored off what was typed and the parse
    of it, never off a queue item — it has none yet. The tiers it can reach are
    narrower than a queued item's: see docs/ARCHITECTURE.md#remove-matching."""

    _VIDEO_LINK = f"https://www.youtube.com/watch?v={_VIDEO}"
    _PLAYLIST = f"https://www.youtube.com/playlist?list={_LIST}"

    def _ask(self, query: str) -> tuple[str, Any]:
        return query, parse_input(query)

    def test_the_paste_itself_is_origin(self) -> None:
        query, source = self._ask(self._VIDEO_LINK)
        assert remove_matcher(self._VIDEO_LINK).tier_of_ask(query, source) is (
            RemoveMode.ORIGIN
        )

    def test_another_spelling_of_the_same_video_reaches_it_at_item(self) -> None:
        """The needle names one song and the request names that song: `-remove
        youtu.be/<id>` cancels a `-play watch?v=<id>` mid-resolve, which is the
        whole point of scoring the parse rather than the text."""
        query, source = self._ask(self._VIDEO_LINK)
        needle = remove_matcher(f"https://youtu.be/{_VIDEO}?si=AAAA")
        assert needle.tier_of_ask(query, source) is RemoveMode.ITEM

    def test_a_song_link_never_drops_a_collection_still_loading(self) -> None:
        """The request names a list, so one song's link is not what it is: a
        playlist mid-walk survives a track link aimed at one of its tracks."""
        query, source = self._ask(
            f"https://www.youtube.com/watch?v={_VIDEO}&list={_LIST}"
        )
        needle = remove_matcher(f"https://youtu.be/{_VIDEO}")
        assert needle.tier_of_ask(query, source) is None

    def test_the_collection_link_reaches_a_collection_still_loading(self) -> None:
        query, source = self._ask(self._PLAYLIST)
        needle = remove_matcher(f"https://www.youtube.com/playlist?list={_LIST}&si=x")
        assert needle.tier_of_ask(query, source) is RemoveMode.COLLECTION

    def test_a_request_before_its_parse_matches_on_what_was_typed_alone(self) -> None:
        """Between dispatch and the parse `source` is None, so only the paste can
        reach the request — no spelling of it can."""
        needle = remove_matcher(f"https://youtu.be/{_VIDEO}")
        assert needle.tier_of_ask(self._VIDEO_LINK, None) is None
        assert (
            remove_matcher(self._VIDEO_LINK).tier_of_ask(self._VIDEO_LINK, None)
            is RemoveMode.ORIGIN
        )

    def test_an_empty_needle_reaches_nothing(self) -> None:
        query, source = self._ask(self._VIDEO_LINK)
        assert remove_matcher("").tier_of_ask(query, source) is None


class TestRemove:
    async def test_removes_matching_and_returns_positions(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        target = _qobj(2, mock_author)
        other = _qobj(1, mock_author)
        duplicate = QueueObject(
            webpage_url="https://yt.com/v=2",
            title="Song 2 again",
            requester=mock_author,
        )
        await gq.put([other, target, duplicate])

        outcome = await remove_by(gq, "https://yt.com/v=2")

        assert outcome.positions == [2, 3]
        assert outcome.removed == [target, duplicate]  # the items, not just where
        assert gq.display_items() == [other]
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_no_match_returns_empty_and_mutates_nothing(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        before = await fake_redis.lrange(store.queue_key(), 0, -1)
        outcome = await remove_by(gq, "https://yt.com/v=none")
        assert (outcome.positions, outcome.removed) == ([], [])
        assert len(gq.display_items()) == 1
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == before

    async def test_removing_everything_deletes_redis_key(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        outcome = await remove_by(gq, "https://yt.com/v=1")
        assert outcome.positions == [1]
        assert await fake_redis.exists(store.queue_key()) == 0

    async def test_matches_an_unresolved_item_by_its_origin(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """An item still waiting to resolve has no URL to match, so the pasted
        collection link is the only thing that can take it out — and it comes back
        in `removed`, which is what earns its play_history row."""
        src = unresolved("Track One", mock_author, user_input="https://sp/p")
        await gq.put([src, _qobj(1, mock_author)])
        outcome = await remove_by(gq, "https://sp/p")
        assert outcome.positions == [1]
        assert outcome.removed == [src]
        assert len(gq.display_items()) == 1

    async def test_matches_an_unresolved_item_by_its_own_track_page(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """Pasting back the link the card shows takes out that one track, while
        its siblings — same origin, no page of their own — stay queued."""
        walked = unresolved(
            "Track One",
            mock_author,
            user_input="https://sp/p",
            webpage_url="https://open.spotify.com/track/abc",
        )
        sibling = unresolved("Track Two", mock_author, user_input="https://sp/p")
        await gq.put([walked, sibling])

        outcome = await gq.remove(
            remove_matcher("https://open.spotify.com/track/abc"), RemoveMode.ITEM
        )

        assert outcome.positions == [1]
        assert outcome.removed == [walked]
        assert outcome.mode is RemoveMode.ITEM
        assert gq.display_items() == [sibling]
        await _assert_mirror_matches(gq, fake_redis, store)


class TestResumeTailDepth:
    """How deep the interjection stack is: the run of parked plays behind the head.
    Index 0 is skipped because it is the song that just cut the line, not
    something waiting to resume."""

    def _tail(self, n: int, requester: Any) -> QueueObject:
        return QueueObject(
            webpage_url=f"https://yt.com/v={n}",
            title=f"Song {n}",
            requester=requester,
            ts=30 * n,
            is_resume=True,
        )

    async def test_empty_queue_is_zero(self, gq_no_redis: GuildQueue) -> None:
        assert gq_no_redis.resume_tail_depth() == 0

    async def test_head_alone_is_zero(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(1, mock_author)])
        assert gq_no_redis.resume_tail_depth() == 0

    async def test_plain_interjection_is_one(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put([_qobj(9, mock_author), self._tail(1, mock_author)])
        assert gq_no_redis.resume_tail_depth() == 1

    async def test_an_in_flight_head_does_not_hide_the_interjection(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The interjected song is not always at display index 0: put_front keeps a
        dequeued-but-uncommitted item ahead of what it inserts, so the run starts
        after the claimed prefix rather than at a fixed index."""
        await gq_no_redis.put([_qobj(7, mock_author)])
        held = gq_no_redis.get_nowait()  # dequeued, display still holds it
        assert held is not None

        await gq_no_redis.put_front([_qobj(9, mock_author), self._tail(1, mock_author)])

        assert gq_no_redis.resume_tail_depth() == 1

    async def test_counts_the_consecutive_run(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq_no_redis.put(
            [_qobj(9, mock_author)] + [self._tail(n, mock_author) for n in (3, 2, 1)]
        )
        assert gq_no_redis.resume_tail_depth() == 3

    async def test_ordinary_songs_are_not_counted(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Songs queued normally were never interrupted, so they park no play.
        Counting them would report depth as "queue length" on any guild that had
        ever interjected."""
        await gq_no_redis.put(
            [
                _qobj(9, mock_author),
                self._tail(1, mock_author),
                _qobj(5, mock_author),
                _qobj(6, mock_author),
            ]
        )
        assert gq_no_redis.resume_tail_depth() == 1

    async def test_a_tail_separated_from_the_others_still_counts(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Adjacency is not what makes a play parked: `--now` takes a whole playlist,
        so the layout is [head, *playlist, tail] and a consecutive-run count reads 0
        for every playlist interjection and for a stack of them."""
        await gq_no_redis.put(
            [
                _qobj(9, mock_author),
                self._tail(1, mock_author),
                _qobj(5, mock_author),
                self._tail(2, mock_author),
            ]
        )
        assert gq_no_redis.resume_tail_depth() == 2

    async def test_a_head_that_is_itself_a_tail_is_not_counted(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The head is about to play, so it is a live fragment rather than a
        parked one — the same one-play-one-count rule has_resume_tail encodes."""
        await gq_no_redis.put([self._tail(1, mock_author), self._tail(2, mock_author)])
        assert gq_no_redis.resume_tail_depth() == 1

    async def test_a_search_entry_is_not_a_parked_play(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        """An unresolved search has never played, so it parks nothing — but it no
        longer hides the tails behind it either, which is exactly the shape a
        Spotify playlist `--now` produces: [head, *lazy searches, tail]."""
        await gq_no_redis.put(
            [
                _qobj(9, mock_author),
                self._tail(1, mock_author),
                unresolved("something", mock_author),
                self._tail(2, mock_author),
            ]
        )
        assert gq_no_redis.resume_tail_depth() == 2


# ── crash recovery ────────────────────────────────────────────────────────────


class TestRestoreEntries:
    async def test_a_search_entry_keeps_its_requester_through_restore(
        self, gq: GuildQueue
    ) -> None:
        """A restart is when the fallback requester is most wrong: the player that
        restores these was built by whoever's command brought the bot back. The id
        is resolved here rather than at dequeue, through the guild and then the
        bot's user cache, so a member who has left still keeps their plays."""
        left_the_guild = stub_requester(424242424242424242, "Gone")
        gq._guild.get_member = MagicMock(return_value=None)
        gq._user_lookup = lambda uid: (
            left_the_guild if uid == 424242424242424242 else None
        )
        entry = SongQueueEntry(
            webpage_url="",
            title="",
            requester_id=424242424242424242,
            search="ytsearch:abc",
        )
        assert await gq.restore_entries([entry]) == 1
        assert gq.display_items()[0].requester is left_the_guild

    async def test_the_search_a_resolved_item_came_from_rehydrates(
        self, gq: GuildQueue
    ) -> None:
        entry = SongQueueEntry(
            webpage_url="https://www.youtube.com/watch?v=NJAv_7lHUIU",
            title="Kesariya",
            requester_id=None,
            resolved_term="Kesariya Arijit Singh",
            resolved_isrc="INS172203702",
            resolved_secs=268,
        )
        assert await gq.restore_entries([entry, _unresolved_entry()]) == 2
        items = gq.display_items()
        assert items[0].resolved_from == SearchAsk(
            term="Kesariya Arijit Singh", isrc="INS172203702", secs=268
        )
        assert items[1].resolved_from is None

    async def test_the_isrc_rehydrates(self, gq: GuildQueue) -> None:
        """The recording a collection walk named has to survive a restart, or
        the restored track resolves by title, which is the music video."""
        assert await gq.restore_entries([_unresolved_entry(isrc="GBAHS1600463")]) == 1
        assert gq.display_items()[0].isrc == "GBAHS1600463"

    async def test_an_entry_without_a_requester_is_kept(self, gq: GuildQueue) -> None:
        """An entry whose requester id is null restores against the guild owner
        rather than being dropped."""
        assert await gq.restore_entries([_unresolved_entry()]) == 1
        assert gq.display_items()[0].requester is gq._guild.owner

    async def test_the_callers_fallback_is_taken_before_the_owner(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """The restore hands the player's last author down. Without it an entry
        with no requester id rests entirely on `guild.owner`, which is uncached
        exactly when a restart is still filling its caches."""
        mock_guild.owner = None
        count = await gq.restore_entries(
            [_unresolved_entry()], requester_fallback=mock_author
        )
        assert count == 1
        assert gq.display_items()[0].requester is mock_author

    async def test_an_entry_nobody_can_be_found_for_is_reported(
        self,
        gq: GuildQueue,
        mock_guild: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A dropped entry is still on the Redis list, and the next mutation that
        rebuilds the mirror writes the shorter queue back — so the count has to
        reach the log rather than only the return value."""
        mock_guild.owner = None
        mock_guild.get_member = MagicMock(return_value=None)
        with caplog.at_level(logging.WARNING):
            count = await gq.restore_entries(
                [_unresolved_entry("y"), _unresolved_entry("z")]
            )
        assert count == 0
        assert gq.display_items() == []
        assert "dropped 2 restored queue entries" in caplog.text

    async def test_an_empty_restore_still_reports_zero(
        self,
        gq: GuildQueue,
        mock_guild: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The INFO line is unconditional, and it is the whole log output of a
        restore: an operator reading a restart needs the zero as much as any
        other count, and a guild that restored nothing prints nothing else."""
        with caplog.at_level(logging.INFO, logger="src.guild_queue"):
            assert await gq.restore_entries([]) == 0
        assert f"Restored 0 queued songs for guild {mock_guild.id}" in caplog.text

    async def test_the_restore_line_counts_what_the_snapshot_could_not_read(
        self,
        gq: GuildQueue,
        mock_guild: MagicMock,
        mock_author: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Without the count, "Restored 1" reads as a one-song queue rather than
        as a three-entry list two of whose entries were dropped upstream."""
        mock_guild.get_member = MagicMock(return_value=mock_author)
        with caplog.at_level(logging.INFO, logger="src.guild_queue"):
            assert (
                await gq.restore_entries([self._entry(1, mock_author.id)], unreadable=2)
                == 1
            )
        assert (
            f"Restored 1 queued songs for guild {mock_guild.id}, past 2 the "
            "snapshot could not read" in caplog.text
        )

    def _entry(self, n: int, requester_id: int) -> SongQueueEntry:
        return SongQueueEntry(
            webpage_url=f"https://yt.com/v={n}",
            title=f"Song {n}",
            requester_id=requester_id,
            duration=100 + n,
        )

    async def test_restores_in_order_in_memory_only(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=mock_author)
        count = await gq.restore_entries(
            [self._entry(1, mock_author.id), self._entry(2, mock_author.id)]
        )
        assert count == 2
        assert not gq.mirror_dirty
        items = gq.display_items()
        assert [queue_object(i).webpage_url for i in items] == [
            "https://yt.com/v=1",
            "https://yt.com/v=2",
        ]
        assert queue_object(items[0]).requester is mock_author
        assert queue_object(items[0]).duration == 101
        # In-memory only: the entries were already on the Redis list, and a
        # restore that keeps every one of them leaves that list correct.
        assert await fake_redis.exists(store.queue_key()) == 0
        assert not gq.mirror_dirty

    async def test_a_restored_search_keeps_what_the_listing_shows(
        self, gq: GuildQueue
    ) -> None:
        """Dropped here, a restart turns every queued album track back into
        "resolving..." with no length."""
        entry = SongQueueEntry(
            webpage_url="https://open.spotify.com/track/abc",
            title="DNA.",
            requester_id=None,
            uploader="Kendrick Lamar",
            duration=185,
            search="ytsearch:DNA. Kendrick Lamar",
        )
        assert await gq.restore_entries([entry]) == 1

        (item,) = gq.display_items()
        assert (item.title, item.uploader, item.duration, item.webpage_url) == (
            "DNA.",
            "Kendrick Lamar",
            185,
            "https://open.spotify.com/track/abc",
        )

    async def test_departed_member_falls_back_to_owner(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=None)
        count = await gq.restore_entries([self._entry(1, 12345)])
        assert count == 1
        assert queue_object(gq.display_items()[0]).requester is mock_guild.owner

    async def test_a_departed_member_still_resolves_through_the_user_cache(
        self, mock_guild: MagicMock, store: GuildRedisStore
    ) -> None:
        """_rehydrate's second leg: an id no longer a member of this guild still
        resolves through the bot's user cache. Without it the whole restored
        snapshot lands on the fallback, archiving one person's plays under
        another's name."""
        departed = MagicMock()
        departed.id = 4242
        mock_guild.get_member = MagicMock(return_value=None)
        gq = GuildQueue(
            mock_guild,
            store,
            user_lookup=lambda uid: departed if uid == 4242 else None,
        )

        assert await gq.restore_entries([self._entry(1, 4242)]) == 1

        assert queue_object(gq.display_items()[0]).requester is departed

    async def test_the_user_cache_leg_still_falls_back_when_it_misses(
        self, mock_guild: MagicMock, store: GuildRedisStore
    ) -> None:
        """A second chance, not a replacement: an id neither cache knows lands on
        the fallback rather than dropping the song."""
        mock_guild.get_member = MagicMock(return_value=None)
        gq = GuildQueue(mock_guild, store, user_lookup=lambda _uid: None)

        assert await gq.restore_entries([self._entry(1, 4242)]) == 1

        assert queue_object(gq.display_items()[0]).requester is mock_guild.owner

    async def test_unresolvable_requester_drops_entry(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=None)
        mock_guild.owner = None
        count = await gq.restore_entries([self._entry(1, 12345)])
        assert count == 0
        assert gq.qsize() == 0

    async def test_a_dropped_entry_marks_the_mirror_stale(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        """The list keeps the dropped entry at its position and the deque does
        not, so the next LPOP — positional — would retire its neighbour and leave
        the last song on the list to replay after the next restart."""
        mock_guild.owner = None
        mock_guild.get_member = MagicMock(
            side_effect=lambda uid: mock_author if uid == mock_author.id else None
        )
        nobodys = SongQueueEntry(
            webpage_url="https://yt.com/v=2", title="Song 2", requester_id=None
        )
        entries = [
            self._entry(1, mock_author.id),
            nobodys,
            self._entry(3, mock_author.id),
        ]
        for entry in entries:
            await store.push_queue(entry)

        assert await gq.restore_entries(entries) == 2
        assert gq.mirror_dirty
        assert await fake_redis.llen(store.queue_key()) == 3

        # Two song starts settled the way the playback loop settles them: a stale
        # mirror is REPLACED from memory, a clean one LPOPed.
        for _ in range(2):
            item = await gq.get()
            stale = gq.mirror_dirty
            async with gq.commit_dequeue(gq.generation) as ok:
                assert ok
                if stale:
                    landed = await store.rebuild_queue(gq.mirror_entries())
                else:
                    await gq.redis_pop_for(item)
                    landed = True
                gq.note_mirror_write(landed=landed, retired=not stale)

        assert gq.display_items() == []
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == []

    async def test_an_unreadable_entry_marks_the_mirror_stale(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        """An entry the snapshot could not parse never reaches restore_entries,
        but it still sits on the list at its position, so the restore has to
        learn the count and mark the mirror stale the same way it does for an
        entry it dropped itself."""
        mock_guild.get_member = MagicMock(return_value=mock_author)
        readable = [self._entry(1, mock_author.id), self._entry(3, mock_author.id)]
        await store.push_queue(readable[0])
        await fake_redis.rpush(store.queue_key(), b"not json")
        await store.push_queue(readable[1])

        assert await gq.restore_entries(readable, unreadable=1) == 2
        assert gq.mirror_dirty
        assert await fake_redis.llen(store.queue_key()) == 3

        item = await gq.get()
        async with gq.commit_dequeue(gq.generation) as ok:
            assert ok
            landed = await store.rebuild_queue(gq.mirror_entries())
            gq.note_mirror_write(landed=landed, retired=False)
        assert not gq.mirror_dirty
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == [
            readable[1].to_redis()
        ]
        assert queue_object(item).webpage_url == "https://yt.com/v=1"

    async def test_interjection_flags_rehydrate(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        mock_guild.get_member.return_value = mock_author
        entry = SongQueueEntry(
            webpage_url="https://yt.com/v=1",
            title="Resume Tail",
            requester_id=mock_author.id,
            ts=151,
            is_resume=True,
            start_paused=True,
        )
        assert await gq.restore_entries([entry]) == 1
        item = gq.display_items()[0]
        assert isinstance(item, QueueObject)
        assert item.is_resume is True
        assert item.start_paused is True
        assert item.interjected is False
        assert item.ts == 151

    async def test_origin_rehydrates_on_the_song_branch(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """The hop a plain `-play <search text>` takes. The restart end-to-end
        covers only the search branch, so dropping this carry left `-remove <search
        text>` broken after a restart with nothing red."""
        mock_guild.get_member.return_value = mock_author
        typed = "never gonna give you up"
        entry = SongQueueEntry(
            webpage_url="https://yt.com/v=1",
            title="Song 1",
            requester_id=mock_author.id,
            user_input=typed,
        )
        assert await gq.restore_entries([entry]) == 1

        (restored,) = gq.display_items()
        assert isinstance(restored, QueueObject)
        assert restored.user_input == typed
        assert remove_matcher(typed).tier_of(restored) is RemoveMode.ORIGIN

    async def test_origin_rehydrates_on_the_search_branch(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """The song branch already carried user_input; the search branch is the new
        leg, and it is the one that matters — a lazy Spotify-playlist track holds
        that link nowhere else, so losing it here breaks -remove after a restart."""
        mock_guild.get_member.return_value = mock_author
        album = "https://open.spotify.com/album/abc123"
        assert (
            await gq.restore_entries([_unresolved_entry("Track One", user_input=album)])
            == 1
        )
        (restored,) = gq.display_items()
        assert restored.user_input == album

    async def test_enqueue_stamps_rehydrate_with_the_entry(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """_rehydrate is the entry → item hop for the whole restored queue, and the
        stamps must survive it: they are carried and never restamped, so a
        crash-recovered song archives the position it was originally queued at."""
        mock_guild.get_member.return_value = mock_author
        song = SongQueueEntry(
            webpage_url="https://yt.com/v=1",
            title="Song 1",
            requester_id=mock_author.id,
            queued_at=1752529000.5,
            queue_position=3,
        )
        assert await gq.restore_entries([song]) == 1
        (restored,) = gq.display_items()
        assert (
            restored.queued_at,
            restored.queue_position,
        ) == (1752529000.5, 3)

    async def test_an_unresolved_entry_rehydrates_as_an_unresolved_item(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        count = await gq.restore_entries([_unresolved_entry("abc")])
        assert count == 1
        item = gq.display_items()[0]
        assert (item.search, item.title, item.webpage_url) == (
            "ytsearch:abc",
            "",
            "",
        )

    async def test_a_song_entry_carrying_a_search_rehydrates_unresolved(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """A "qobj" entry with a search term comes back as an item nothing may
        stream yet, its display fields intact; without the term it would look
        resolved with no URL to stream. It re-serializes as the same shape."""
        mock_guild.get_member.return_value = mock_author
        written = SongQueueEntry(
            webpage_url="https://open.spotify.com/track/abc",
            title="DNA.",
            requester_id=mock_author.id,
            duration=185,
            uploader="Kendrick Lamar",
            search="ytsearch:DNA. Kendrick Lamar",
        ).to_redis()
        entry = parse_queue_entry(written)
        assert isinstance(entry, SongQueueEntry)
        assert await gq.restore_entries([entry]) == 1
        item = gq.display_items()[0]
        assert item.unresolved
        assert (item.search, item.title, item.webpage_url, item.duration) == (
            "ytsearch:DNA. Kendrick Lamar",
            "DNA.",
            "https://open.spotify.com/track/abc",
            185,
        )
        rewritten = _to_entry(item)
        assert isinstance(rewritten, SongQueueEntry)
        assert rewritten.search == "ytsearch:DNA. Kendrick Lamar"

    async def test_a_term_only_song_entry_comes_back_labelled_by_its_term(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """The other shape the term can arrive in: a track the walk named no row
        for, so the display fields are empty and the term is all there is. It
        proves the paths that read an unresolved item off this entry —
        `unresolved`, item_label's term leg, and the term _to_entry writes back.

        It does not reach the fields only a "qobj" entry can carry alongside a
        term — thumbnail, the interjection flags, played_at and the np_* trio.
        Nothing sets those on an item that has not resolved.
        """
        mock_guild.get_member.return_value = mock_author
        written = SongQueueEntry(
            webpage_url="",
            title="",
            requester_id=mock_author.id,
            search="ytsearch:mystery track",
        ).to_redis()
        entry = parse_queue_entry(written)
        assert isinstance(entry, SongQueueEntry)
        assert await gq.restore_entries([entry]) == 1
        item = gq.display_items()[0]
        assert item.unresolved
        assert item_label(item) == "mystery track"
        rewritten = _to_entry(item)
        assert isinstance(rewritten, SongQueueEntry)
        assert rewritten.search == "ytsearch:mystery track"


# A queue entry at rest, as a byte literal: the bytes are what LREM matches, so
# an entry a restore rewrites has to be compared against them and not against
# whatever the writer happens to produce.
_ENTRY_SEARCH = (
    b'{"type":"qobj","webpage_url":"https://open.spotify.com/track/abc",'
    b'"title":"DNA.","requester_id":222222222222222222,"ts":null,'
    b'"user_input":null,"duration":185,"uploader":"Kendrick Lamar",'
    b'"thumbnail":null,"persisted":true,"interjected":false,"is_resume":false,'
    b'"start_paused":false,"queued_at":0.0,"queue_position":0,"query_source":"",'
    b'"played_at":0.0,"np_message_id":0,"np_channel_id":0,"np_dedicated":false,'
    b'"ytsearch":"ytsearch:DNA. Kendrick Lamar"}'
)
# The same entry with a null requester — what a restore has to fill in.
_ENTRY_NO_REQUESTER = (
    b'{"type":"qobj","webpage_url":"","title":"","requester_id":null,"ts":null,'
    b'"user_input":null,"duration":null,"uploader":null,"thumbnail":null,'
    b'"persisted":true,"interjected":false,"is_resume":false,'
    b'"start_paused":false,"queued_at":0.0,"queue_position":0,"query_source":"",'
    b'"played_at":0.0,"np_message_id":0,"np_channel_id":0,"np_dedicated":false,'
    b'"ytsearch":"ytsearch:x"}'
)


class TestARestoredEntryReSerializesToItself:
    """Every LREM and every mirror rebuild re-serializes a restored item, and a
    byte that differs there misses the entry the list holds. A restore that has
    to invent a value — a requester nobody named — moves the bytes once and
    holds them after; everything else does not move them at all."""

    @staticmethod
    async def _settle(gq: GuildQueue, written: bytes) -> tuple[bytes, bytes]:
        """`written` restored and re-serialized, twice over, so the second pass
        reads back what the first pass wrote."""
        passes: list[bytes] = []
        for _ in range(2):
            entry = parse_queue_entry(written)
            assert entry is not None
            assert await gq.restore_entries([entry]) == 1
            written = _to_entry(gq.display_items()[-1]).to_redis()
            passes.append(written)
        return passes[0], passes[1]

    async def test_an_entry_with_no_requester_settles_with_one(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        """An entry naming no requester restores against the owner, and that id
        is on the bytes from then on — which is only settled because the second
        restore resolves the id the first one wrote."""
        owner = mock_guild.owner
        mock_guild.get_member = MagicMock(
            side_effect=lambda uid: owner if uid == owner.id else None
        )

        first, second = await self._settle(gq, _ENTRY_NO_REQUESTER)

        assert f'"requester_id":{owner.id}'.encode() in first
        assert first != _ENTRY_NO_REQUESTER
        assert second == first

    async def test_an_unresolved_entry_survives_untouched(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """A track still waiting to resolve is the case with a key the writer can
        omit, so it is the one a restart could move: it does not."""
        mock_guild.get_member = MagicMock(return_value=mock_author)

        first, second = await self._settle(gq, _ENTRY_SEARCH)

        assert (first, second) == (_ENTRY_SEARCH, _ENTRY_SEARCH)


class TestRestoreInternsWhatEveryTrackRepeats:
    async def test_a_restored_collection_shares_one_copy_of_each(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """json.loads hands every row its own str, so a 10,000-track playlist restores
        10,000 copies of one collection id, one pasted link and one token. Interned
        at the one construction path, they are one object each."""
        mock_guild.get_member.return_value = mock_author
        entries = [
            SongQueueEntry(
                webpage_url="",
                title="",
                requester_id=mock_author.id,
                search=f"ytsearch:T{n}",
                user_input="https://open.spotify.com/playlist/pid123",
                query_source="spotify.com",
                collection_id="pid123",
            )
            for n in range(3)
        ]

        assert await gq.restore_entries(entries) == 3

        items = gq.display_items()
        first = items[0]
        assert all(i.collection_id is first.collection_id for i in items)
        assert all(i.user_input is first.user_input for i in items)
        assert all(i.query_source is first.query_source for i in items)


class TestRestoreCrashed:
    def _crashed_entry(self, requester_id: int | None) -> SongQueueEntry:
        return SongQueueEntry(
            webpage_url="https://yt.com/v=crash",
            title="Crashed",
            requester_id=requester_id,
            ts=95,
            persisted=False,
        )

    async def test_requeues_with_position_and_persisted_false(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=mock_author)
        assert await gq.restore_crashed(
            self._crashed_entry(mock_author.id), requester_fallback=mock_guild.me
        )
        item = gq.display_items()[0]
        assert item.ts == 95
        assert queue_object(item).persisted is False
        assert queue_object(item).requester is mock_author

    async def test_it_goes_to_the_front_even_with_a_queue_behind_it(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """ "At the front of the line" is the contract, and its one caller runs on an
        empty deque, where an append satisfies it by accident. The crashed song was
        PLAYING, so behind the restored queue it would return after songs queued
        while it was mid-play."""
        mock_guild.get_member = MagicMock(return_value=mock_author)
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])

        assert await gq.restore_crashed(
            self._crashed_entry(mock_author.id), requester_fallback=mock_guild.me
        )

        assert [queue_object(i).title for i in gq.display_items()] == [
            "Crashed",
            "Song 1",
            "Song 2",
        ]

    async def test_it_goes_ahead_of_pending_but_behind_a_claim(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        """Front means the PENDING front. Ahead of a claimed item it would break the
        claimed-prefix invariant Redis's LPOP retirement depends on."""
        mock_guild.get_member = MagicMock(return_value=mock_author)
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        await gq.get()  # Song 1 claimed

        assert await gq.restore_crashed(
            self._crashed_entry(mock_author.id), requester_fallback=mock_guild.me
        )

        assert [queue_object(i).title for i in gq.display_items()] == [
            "Song 1",
            "Crashed",
            "Song 2",
        ]
        assert gq._cursor == 1

    async def test_carries_the_enqueue_stamps_of_the_original_enqueue(
        self, gq: GuildQueue, mock_guild: MagicMock, mock_author: MagicMock
    ) -> None:
        # The crashed song archives where it was queued, not where the restart
        # put it — it goes to the front on recovery, which is not position 0.
        mock_guild.get_member = MagicMock(return_value=mock_author)
        entry = replace(
            self._crashed_entry(mock_author.id),
            queued_at=1752529000.5,
            queue_position=6,
        )
        assert await gq.restore_crashed(entry, requester_fallback=mock_guild.me)
        item = queue_object(gq.display_items()[0])
        assert (item.queued_at, item.queue_position) == (
            1752529000.5,
            6,
        )

    async def test_fallback_used_when_member_gone(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=None)
        fallback = mock_guild.me
        assert await gq.restore_crashed(
            self._crashed_entry(12345), requester_fallback=fallback
        )
        assert queue_object(gq.display_items()[0]).requester is fallback

    async def test_no_requester_id_goes_straight_to_fallback(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        mock_guild.get_member = MagicMock(return_value=None)
        assert await gq.restore_crashed(
            self._crashed_entry(None), requester_fallback=mock_guild.me
        )
        mock_guild.get_member.assert_not_called()

    async def test_unresolvable_returns_false_and_enqueues_nothing(
        self, gq: GuildQueue, mock_guild: MagicMock
    ) -> None:
        # Member gone AND no fallback resolvable (guild.me and guild.owner
        # both None — the caller passes `me or owner`, and _rehydrate's own
        # owner default must also come up empty).
        mock_guild.get_member = MagicMock(return_value=None)
        mock_guild.owner = None
        assert not await gq.restore_crashed(
            self._crashed_entry(12345), requester_fallback=None
        )
        assert gq.qsize() == 0
        assert gq.display_items() == []


# ── display access ────────────────────────────────────────────────────────────


class TestDisplayAccess:
    async def test_display_items_returns_copy(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        items = gq.display_items()
        items.clear()  # mutating the copy must not touch the queue
        assert len(gq.display_items()) == 1

    async def test_peek_next(self, gq: GuildQueue, mock_author: MagicMock) -> None:
        assert gq.peek_next() is None
        first = _qobj(1, mock_author)
        await gq.put([first, _qobj(2, mock_author)])
        assert gq.peek_next() is first


# ── loop dequeue bookkeeping ──────────────────────────────────────────────────


class TestDequeueBookkeeping:
    async def test_redis_pop_for_persisted_item(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])
        assert await gq.redis_pop_for(_qobj(1, mock_author)) is True
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 1

    async def test_redis_pop_skipped_for_unpersisted_item(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        # Nothing to pop is a landed pop: the list already agrees.
        assert await gq.redis_pop_for(_qobj(99, mock_author, persisted=False)) is True
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 1  # untouched

    async def test_explicit_persisted_false_beats_the_none_default(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """item=None defaults to popping; the override is the only way a caller
        whose claim is not a QueueObject can say otherwise. The playback loop's
        prefetched branch is that caller."""
        await gq.put([_qobj(1, mock_author)])
        await gq.redis_pop_for(None, persisted=False)
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 1

        # And the default still pops, so the override is doing the work rather
        # than the call shape.
        await gq.redis_pop_for(None)
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 0

    async def test_finish_failed_dequeue_forwards_the_override(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """The loop's outer handler settles a prefetched claim with item=None and
        persisted=False. Dropping the forward LPOPs a real entry for a head that
        never had one."""
        await gq.put([_qobj(1, mock_author)])  # the real, persisted entry
        seed_queue(gq, _qobj(99, mock_author, persisted=False))
        _ = await gq.get()  # the prefetch's claim, as the loop takes it
        await gq.finish_failed_dequeue(
            None, context="unhandled loop error", persisted=False
        )
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 1
        assert gq._cursor == 0  # settled in memory either way

    async def test_a_settled_claim_does_not_take_the_mirror_with_it(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """A clear() during a resolve retires the claim and resets the cursor, so
        the release below is a no-op — and the LPOP must be too. The mirror by then
        holds only what was queued AFTER the clear, and an LPOP is at-most-once, so
        it would take an unrelated song with no error and no second copy."""
        await gq.put([_qobj(1, mock_author)])
        claimed = await gq.get()  # the loop, mid-resolve

        await gq.clear()  # -clear lands
        await gq.put(  # -play refills, memory and mirror agree
            [_qobj(2, mock_author), _qobj(3, mock_author), _qobj(4, mock_author)]
        )

        await gq.finish_failed_dequeue(claimed, context="failed-song pop")

        # Contents, not counts: an LPOP here takes the HEAD, so the survivors are
        # still a valid-looking list one song short.
        assert len(gq.display_items()) == 3
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_finishing_a_dequeue_with_nothing_claimed_says_so(
        self,
        gq: GuildQueue,
        mock_author: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The settle is gated on the claim (asserted above); the warning is the
        only trace that a caller tried to retire a claim a clear() already took,
        and it has to name the caller's context to be worth reading."""
        await gq.put([_qobj(1, mock_author)])
        claimed = await gq.get()
        await gq.clear()
        with caplog.at_level(logging.WARNING, logger="src.guild_queue"):
            await gq.finish_failed_dequeue(claimed, context="resolve failure")
        assert "resolve failure" in caplog.text
        assert "leaving the mirror alone" in caplog.text

    async def test_pop_display_head_pops(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        # Claim first, as every caller does — this runs only from
        # finish_failed_dequeue, which is reached after a get().
        await gq.get()
        assert gq.try_release() is True
        assert gq.display_items() == []

    async def test_try_pop_display_head(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        assert gq.try_release() is False
        await gq.put([_qobj(1, mock_author)])
        await gq.get()  # the claim this settles
        assert gq.try_release() is True
        assert gq.display_items() == []

    async def test_commit_dequeue_shares_the_bulk_mutation_lock(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """commit_dequeue() and the bulk ops really do serialize on one
        lock — a held lock blocks clear() until released. (Whitebox: the lock
        is deliberately not part of the public API since Phase 5.)"""
        await gq.put([_qobj(1, mock_author)])
        async with gq._mutex:
            clear_task = asyncio.create_task(gq.clear())
            await asyncio.sleep(0)
            assert not clear_task.done()  # blocked on the lock we hold
        cleared = await clear_task
        assert len(cleared) == 1

    async def test_finish_failed_dequeue_triplet(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """One call settles a failed claim on both legs: the deque head
        popped, Redis LPOPed, the claim settled."""
        item = _qobj(1, mock_author)
        await gq.put([item])
        _ = await gq.get()  # the loop dequeued it
        await gq.finish_failed_dequeue(item)
        assert gq.display_items() == []
        assert await fake_redis.exists(store.queue_key()) == 0
        assert gq._cursor == 0  # every claim settled

    async def test_finish_failed_dequeue_skips_redis_for_unpersisted(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])  # the real, persisted entry
        crashed = _qobj(99, mock_author, persisted=False)
        seed_queue(gq, crashed)
        _ = await gq.get()
        await gq.finish_failed_dequeue(crashed)
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 1  # persisted entry untouched

    async def test_commit_dequeue_true_then_false_after_clear(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.get()  # the claim the first commit settles
        generation = gq.generation
        async with gq.commit_dequeue(generation) as committed:
            assert committed is True
        await gq.clear()
        async with gq.commit_dequeue(generation) as committed:
            assert committed is False


# ── requeue_front ─────────────────────────────────────────────────────────────


class TestRequeueFront:
    async def test_restores_item_to_front_in_order(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        a, b, c = (_qobj(n, mock_author) for n in (1, 2, 3))
        await gq.put([a, b, c])
        got = gq.get_nowait()
        assert got is a
        gq.requeue_front(got)
        assert gq.qsize() == 3
        assert gq.display_items() == [a, b, c]
        await _assert_mirror_matches(gq, fake_redis, store)
        assert gq.get_nowait() is a

    async def test_the_claim_goes_back_with_the_item(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        a = _qobj(1, mock_author)
        await gq.put([a])

        gq.requeue_front(gq.get_nowait())

        # The claim went back with the item: it is pending again, and claimable.
        assert gq._cursor == 0
        assert gq.qsize() == 1
        assert gq.get_nowait() is a
        assert gq._cursor == 1  # and the new consumer holds it

    async def test_a_returned_claim_does_not_destroy_a_later_one(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """Two claims are live — the prefetch's, and the loop's, taken while the
        prefetch's cancel awaited. The returned item belongs in its own slot, index
        0; written at the cursor it overwrote the entry loop() had just claimed,
        which the mirror kept, and the commit pops both by position."""
        prefetched, claimed_by_loop, pending = (
            _qobj(n, mock_author) for n in (1, 2, 3)
        )
        await gq.put([prefetched, claimed_by_loop, pending])
        assert gq.get_nowait() is prefetched
        assert gq.get_nowait() is claimed_by_loop

        gq.requeue_front(prefetched)

        # Nothing destroyed, nothing duplicated, order untouched — and one claim
        # given back, so the newest entry is pending again.
        assert gq.display_items() == [prefetched, claimed_by_loop, pending]
        assert gq._cursor == 1
        assert gq.qsize() == 2
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_accepts_resolved_substitute(
        self, gq_no_redis: GuildQueue, mock_author: MagicMock
    ) -> None:
        # An unresolved item dequeued by the prefetch comes back resolved.
        src = unresolved("artist song", mock_author)
        await gq_no_redis.put([src])
        gq_no_redis.get_nowait()
        resolved = _qobj(9, mock_author)
        gq_no_redis.requeue_front(resolved)
        assert gq_no_redis.qsize() == 1
        assert gq_no_redis.get_nowait() is resolved


def _restyled(item: QueueObject) -> QueueObject:
    """What _neutralize_prefetch requeues for a flat playlist entry: the same ask,
    with the metadata the stream extraction filled in."""
    assert isinstance(item, QueueObject)
    return replace(item, duration=201, uploader="Channel", thumbnail="https://i/hq.jpg")


def _resolved(source: QueueObject, requester: Any) -> QueueObject:
    """What the prefetch requeues for a search it had already resolved."""
    return replace(
        source,
        webpage_url="https://yt.com/v=resolved",
        title="Resolved",
        requester=requester,
        search="",
    )


class TestRequeueFrontSwap:
    """requeue_front() can swap in an object that serializes differently from the
    entry the list holds. The list keeps that entry, so every write that has to
    match it byte for byte serializes the swapped-in item as the entry it replaced."""

    @pytest.mark.parametrize("kind", ["lazy", "flat"])
    async def test_removing_a_swapped_head_takes_the_lrem_path(
        self,
        kind: str,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        head: Any = (
            unresolved("artist song", mock_author, user_input="https://sp/p")
            if kind == "lazy"
            else _qobj(1, mock_author)
        )
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([head, *keeps])
        claimed = gq.get_nowait()
        swapped = _resolved(head, mock_author) if kind == "lazy" else _restyled(claimed)
        assert _to_entry(swapped).to_redis() != _to_entry(claimed).to_redis()
        gq.requeue_front(swapped)
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, swapped.webpage_url)

        assert outcome.removed == [swapped]
        assert calls == ["remove_queue_entries"], "the LREM missed and rebuilt"
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_swapped_claim_still_guards_its_twin(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """One video listed twice gives two byte-identical entries. Once the first
        copy is swapped and claimed again, the claimed-entry guard must still see
        its listed bytes: an LREM of the pending twin takes the head-most match,
        the claimed copy's entry, and the song start's LPOP then retires the next
        song's."""
        first, second = _qobj(1, mock_author), _qobj(1, mock_author)
        other = _qobj(2, mock_author)
        pads = [_qobj(n, mock_author) for n in range(10, 16)]
        await gq.put([first, other, second, *pads])
        gq.requeue_front(_restyled(gq.get_nowait()))
        gq.get_nowait()
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, second.webpage_url)
        async with gq.commit_dequeue(gq.generation) as committed:
            assert committed
            await gq.redis_pop_for(None)

        assert outcome.removed == [second]
        assert calls == ["rebuild_queue"]
        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert [parse_queue_entry(b).webpage_url for b in stored] == [  # pyright: ignore[reportOptionalMemberAccess]
            item.webpage_url for item in [other, *pads]
        ]

    async def test_a_rebuild_writes_the_swapped_in_item_and_drops_the_record(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """A rebuild writes the swapped-in item's own bytes and the record goes
        with them, so a later removal of that item still takes LREM — against
        the bytes the list now holds."""
        head = _qobj(1, mock_author)
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([head, *keeps])
        swapped = _restyled(gq.get_nowait())
        gq.requeue_front(swapped)
        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert _to_entry(swapped).to_redis() in stored
        assert _to_entry(head).to_redis() not in stored
        assert gq._listed == {}
        calls = _spy_mirror_calls(store)
        await remove_by(gq, swapped.webpage_url)
        assert calls == ["remove_queue_entries"]

    async def test_a_second_swap_keeps_the_first_listed_entry(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        head = _qobj(1, mock_author)
        await gq.put([head])
        gq.requeue_front(_restyled(gq.get_nowait()))
        again = replace(_restyled(gq.get_nowait()), title="Retitled")
        gq.requeue_front(again)

        assert gq._mirror_entry(again) == _to_entry(head)
        assert len(gq._listed) == 1

    @pytest.mark.parametrize("leaves_by", ["commit", "remove", "clear"])
    async def test_the_record_goes_when_its_item_leaves(
        self, leaves_by: str, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        head = _qobj(1, mock_author)
        await gq.put([head, _qobj(2, mock_author)])
        swapped = _restyled(gq.get_nowait())
        gq.requeue_front(swapped)
        assert swapped in gq._listed

        if leaves_by == "commit":
            assert gq.get_nowait() is swapped
            async with gq.commit_dequeue(gq.generation) as committed:
                assert committed
        elif leaves_by == "remove":
            await remove_by(gq, swapped.webpage_url)
        else:
            await gq.clear()

        assert gq._listed == {}


class TestRemovePositions:
    """`-remove --pos`: positions are the queue's numbers when the removal runs,
    claimed head included, all read from one state."""

    async def test_the_last_position_is_removable(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The boundary the other cases never name: with three queued, #3 is the
        last one and is inside the queue, not past its end."""
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)

        outcome = await gq.remove_positions([3])

        assert outcome.removed == [items[2]]
        assert outcome.positions == [3]
        assert outcome.missing == ()
        assert gq.display_items() == items[:2]

    async def test_every_position_is_read_from_the_same_state(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """Removing #3 must not shift #5 onto what was #6."""
        items = [_qobj(n, mock_author) for n in range(1, 8)]
        await gq.put(items)

        outcome = await gq.remove_positions([3, 5])

        assert outcome.removed == [items[2], items[4]]
        assert outcome.positions == [3, 5]
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_repeated_position_removes_one_song(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)

        outcome = await gq.remove_positions([2, 2])

        assert outcome.removed == [items[1]]
        assert gq.display_items() == [items[0], items[2]]

    async def test_a_claimed_position_is_kept_and_reported(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)
        gq.get_nowait()

        outcome = await gq.remove_positions([1, 2])

        assert outcome.removed == [items[1]]
        assert outcome.starting == (1,)
        assert gq.display_items() == [items[0], items[2]]
        assert gq._cursor == 1

    async def test_through_is_kept_and_clears_what_is_before_it(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """`-jump 3`: #1 and #2 go, and #3, the target, heads the queue."""
        items = [_qobj(n, mock_author) for n in range(1, 5)]
        await gq.put(items)

        outcome = await gq.remove_positions([1, 2], through=3)

        assert outcome.removed == items[:2]
        assert outcome.target is items[2]
        assert outcome.missing == ()
        assert gq.display_items() == items[2:]

    async def test_a_through_past_the_end_removes_nothing(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Judged in the same state as what it clears: `-jump 4` on a queue a
        concurrent removal shrank to three must not empty it and skip into nothing."""
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)

        outcome = await gq.remove_positions([1, 2, 3], through=4)

        assert outcome.removed == []
        assert outcome.missing == (4,)
        assert outcome.size == 3
        assert gq.display_items() == items

    async def test_a_position_past_the_end_removes_nothing(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """All or nothing: a mistyped position must not let the rest go through."""
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)

        outcome = await gq.remove_positions([2, 4])

        assert outcome.removed == []
        assert outcome.missing == (4,)
        assert gq.display_items() == items

    async def test_a_front_insert_that_lands_first_moves_what_a_position_names(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """Positions are taken at face value: a `-p --next` whose put wins the
        mutex makes the old #1 the new #2, and #2 removes it."""
        items = [_qobj(n, mock_author) for n in range(1, 4)]
        await gq.put(items)
        inserted = _qobj(99, mock_author)

        await gq._mutex.acquire()
        inserting = asyncio.create_task(gq.put_front([inserted]))
        await asyncio.sleep(0)
        removing = asyncio.create_task(gq.remove_positions([2]))
        await asyncio.sleep(0)
        gq._mutex.release()
        await inserting
        outcome = await removing

        assert outcome.removed == [items[0]]
        assert gq.display_items() == [inserted, items[1], items[2]]


class TestReplaceItem:
    """replace_item() swaps a held slot for a re-minted copy — an enrichment's
    back-fill, a resume tail's card ids — and carries the slot's mirror record,
    so the list's bytes keep matching until a rebuild writes the live object."""

    async def test_the_queue_shows_the_replacement(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        item, other = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([item, other])
        new = replace(item, duration=180)

        assert gq.replace_item(item, new) is True

        assert gq.display_items()[0] is new
        assert gq.display_items() == [new, other]

    async def test_removing_a_replaced_item_takes_the_lrem_path(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        item = _qobj(1, mock_author)
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([item, *keeps])
        new = replace(item, duration=180, uploader="Channel")
        assert _to_entry(new).to_redis() != _to_entry(item).to_redis()
        gq.replace_item(item, new)
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, new.webpage_url)

        assert outcome.removed == [new]
        assert calls == ["remove_queue_entries"], "the LREM missed and rebuilt"
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_rebuild_writes_the_replacement_and_drops_the_record(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        item = _qobj(1, mock_author)
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([item, *keeps])
        new = replace(item, duration=180)
        gq.replace_item(item, new)
        assert new in gq._listed

        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert _to_entry(new).to_redis() in stored
        assert _to_entry(item).to_redis() not in stored
        assert gq._listed == {}

    async def test_the_start_rebuild_drops_the_records_too(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The loop rebuilds through mirror_entries() when the mirror is stale and
        reports through note_mirror_write(): the records go with a landed rebuild
        and stay through a landed LPOP."""
        item, other = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([item, other])
        new = replace(item, duration=180)
        gq.replace_item(item, new)

        gq.note_mirror_write(landed=True, retired=True)  # an LPOP landed
        assert new in gq._listed
        gq.note_mirror_write(landed=False, retired=True)  # stale: the start rebuilds
        assert gq.mirror_entries() == [_to_entry(new), _to_entry(other)]
        gq.note_mirror_write(landed=True, retired=True)
        assert gq._listed == {}
        assert not gq.mirror_dirty

    async def test_an_item_no_longer_held_is_left_alone(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        item, other = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([other])

        assert gq.replace_item(item, replace(item, duration=1)) is False

        assert gq.display_items() == [other]
        assert gq._listed == {}

    async def test_a_claimed_slot_can_be_replaced(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        item, other = _qobj(1, mock_author), _qobj(2, mock_author)
        await gq.put([item, other])
        assert gq.get_nowait() is item
        new = replace(item, duration=180)

        assert gq.replace_item(item, new) is True

        assert gq.claimed_head() is new
        assert gq._mirror_entry(new) == _to_entry(item)
        async with gq.commit_dequeue(gq.generation) as committed:
            assert committed
        assert gq._listed == {}

    async def test_a_swap_during_a_rebuild_keeps_its_record(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """A rebuild serializes before its await and drops the records after it,
        so a swap landing in between is answered by no write: the list holds the
        bytes it replaced and the record has to survive to name them."""
        item = _qobj(1, mock_author)
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([item, *keeps])
        new = replace(item, duration=180, uploader="Channel")
        assert _to_entry(new).to_redis() != _to_entry(item).to_redis()
        real_rebuild = store.rebuild_queue

        async def swap_then_rebuild(entries: Any, **kwargs: Any) -> bool:
            gq.replace_item(item, new)  # the enrich lands inside the await
            return await real_rebuild(entries, **kwargs)

        with patch.object(store, "rebuild_queue", side_effect=swap_then_rebuild):
            assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        assert gq._mirror_entry(new) == _to_entry(item)
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, new.webpage_url)

        assert outcome.removed == [new]
        assert calls == ["remove_queue_entries"], "the LREM missed and rebuilt"
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_swap_after_mirror_entries_keeps_its_record(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """The song start's rebuild has the same window: mirror_entries()
        serializes, the MULTI writes those entries, and note_mirror_write reports
        once it lands. A swap in between keeps its record."""
        item = _qobj(1, mock_author)
        keeps = [_qobj(n, mock_author) for n in range(10, 17)]
        await gq.put([item, *keeps])
        gq.note_mirror_write(landed=False, retired=True)  # the next start rebuilds
        new = replace(item, duration=180, uploader="Channel")

        entries = gq.mirror_entries()
        gq.replace_item(item, new)  # the enrich lands inside the transaction
        assert await store.rebuild_queue(entries)
        gq.note_mirror_write(landed=True, retired=True)

        assert not gq.mirror_dirty
        assert gq._mirror_entry(new) == _to_entry(item)
        calls = _spy_mirror_calls(store)

        await remove_by(gq, new.webpage_url)

        assert calls == ["remove_queue_entries"], "the LREM missed and rebuilt"
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_swap_during_a_rebuild_still_guards_its_twin(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """One video listed twice gives two byte-identical entries. A rebuild that
        lands around the enrich of the CLAIMED copy wrote that copy's pre-swap
        bytes, so the claimed-entry guard must still see them: an LREM of the
        pending twin takes the head-most match, the claimed copy's entry, and the
        song start's LPOP then retires the next song's."""
        first, second = _qobj(1, mock_author), _qobj(1, mock_author)
        other = _qobj(2, mock_author)
        pads = [_qobj(n, mock_author) for n in range(10, 16)]
        await gq.put([first, other, second, *pads])
        assert gq.get_nowait() is first
        enriched = _restyled(first)
        real_rebuild = store.rebuild_queue

        async def swap_then_rebuild(entries: Any, **kwargs: Any) -> bool:
            gq.replace_item(first, enriched)  # the enrich lands inside the await
            return await real_rebuild(entries, **kwargs)

        with patch.object(store, "rebuild_queue", side_effect=swap_then_rebuild):
            assert await gq.shuffle() is ShuffleOutcome.SHUFFLED
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, second.webpage_url)

        assert outcome.removed == [second]
        assert calls == ["rebuild_queue"], "the LREM ate the claimed head's entry"
        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert stored[0] == _to_entry(enriched).to_redis()
        await _assert_mirror_matches(gq, fake_redis, store)


# ── bulk mutations vs in-flight dequeue ───────────────────────────────────────


class TestShuffleWithInFlightDequeue:
    async def test_in_flight_head_keeps_display_and_redis_position(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """The loop is resolving a dequeued item (display/Redis heads uncommitted);
        -shuffle must reorder only the pending items and carry the in-flight head
        through on both legs, or the commit retires someone else's entry."""
        items = [_qobj(n, mock_author) for n in range(1, 6)]
        await gq.put(items)
        in_flight = await gq.get()  # the loop's dequeue; commit comes later

        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        display = gq.display_items()
        assert display[0] is in_flight
        assert len(display) == 5
        assert gq.qsize() == 4
        assert sorted(id(i) for i in display[1:]) == sorted(id(i) for i in items[1:])
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 5
        assert parse_queue_entry(redis_items[0]) == SongQueueEntry.from_queue_object(
            queue_object(in_flight)
        )

        # The loop finishes resolving and commits, exactly as musicplayer
        # does: display pop + the start transaction's LPOP.
        async with gq.commit_dequeue(gq.generation) as committed:
            assert committed is True
        await store.pop_queue()
        await _assert_mirror_matches(gq, fake_redis, store)
        redis_after = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert [parse_queue_entry(r) for r in redis_after] == [
            SongQueueEntry.from_queue_object(queue_object(i))
            for i in gq.display_items()
        ]

    async def test_unpersisted_in_flight_head_kept_on_display_not_redis(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_guild: MagicMock,
        mock_author: MagicMock,
    ) -> None:
        """The crash-recovered head (persisted=False) mid-resolve: shuffle
        must keep its display-head position but never write it to Redis."""
        mock_guild.get_member = MagicMock(return_value=mock_author)
        crashed = SongQueueEntry(
            webpage_url="https://yt.com/v=crash",
            title="Crashed",
            requester_id=mock_author.id,
            persisted=False,
        )
        assert await gq.restore_crashed(crashed, requester_fallback=mock_guild.me)
        await gq.put([_qobj(n, mock_author) for n in range(1, 5)])
        in_flight = await gq.get()
        assert queue_object(in_flight).persisted is False

        assert await gq.shuffle() is ShuffleOutcome.SHUFFLED

        assert gq.display_items()[0] is in_flight
        assert len(gq.display_items()) == 5
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert len(redis_items) == 4  # the crashed head is never persisted


def _spy_mirror_calls(store: GuildRedisStore) -> list[str]:
    """Record which whole-list write a mutation reaches for, in order."""
    calls: list[str] = []
    for name in ("rebuild_queue", "remove_queue_entries", "delete_queue"):
        original = getattr(store, name)

        def spy(*args: Any, _n: str = name, _o: Any = original, **kw: Any) -> Any:
            calls.append(_n)
            return _o(*args, **kw)

        setattr(store, name, spy)
    return calls


async def _stall_one_put(
    gq: GuildQueue, store: GuildRedisStore, item: QueueObject
) -> None:
    """Put one song through the cancellation the place lock's bound produces: the
    deque takes it, the RPUSH never returns, and the queue is left knowing only
    that the list no longer matches."""
    stall = asyncio.Event()

    async def _hang(*_a: Any, **_k: Any) -> bool:
        await stall.wait()
        return True

    original = store.push_queue
    store.push_queue = _hang
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await gq.put([item])
    finally:
        store.push_queue = original


class TestStaleMirror:
    """The queue's record of a start transaction whose list leg did not land:
    the list is then one entry ahead of memory, and only a write that REPLACES
    it can repair that. note_mirror_write is the loop's report; a bulk rebuild
    clears the flag in passing; the LREM shortcut is refused over a stale list,
    because LREM keeps whatever it does not name."""

    def test_only_a_missed_retirement_makes_the_mirror_stale(
        self, gq: GuildQueue
    ) -> None:
        assert not gq.mirror_dirty
        gq.note_mirror_write(landed=False, retired=False)  # state-only write
        assert not gq.mirror_dirty
        gq.note_mirror_write(landed=False, retired=True)  # the LPOP did not land
        assert gq.mirror_dirty
        gq.note_mirror_write(landed=False, retired=False)  # still stale
        assert gq.mirror_dirty
        gq.note_mirror_write(landed=True, retired=True)  # a rebuild landed
        assert not gq.mirror_dirty

    def test_mirror_entries_are_what_a_rebuild_writes(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The persisted subset, claimed prefix included: a claimed entry is still
        on the list until its own LPOP, and a persisted=False head never was."""
        seed_queue(
            gq,
            _qobj(1, mock_author, persisted=False),
            _qobj(2, mock_author),
            _qobj(3, mock_author),
        )
        gq.get_nowait()  # claim the unpersisted head
        gq.get_nowait()  # and the first persisted entry
        blobs = [e.to_redis() for e in gq.mirror_entries()]
        assert [b"v=2" in b for b in blobs] == [True, False]
        assert [b"v=3" in b for b in blobs] == [False, True]

    async def test_a_bulk_rebuild_repairs_a_stale_mirror(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(n, mock_author) for n in range(1, 5)])
        await fake_redis.lpush(store.queue_key(), b"stale-head")  # a missed LPOP
        gq.note_mirror_write(landed=False, retired=True)

        await gq.shuffle()

        assert not gq.mirror_dirty
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_clear_repairs_a_stale_mirror(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        gq.note_mirror_write(landed=False, retired=True)
        await gq.clear()
        assert not gq.mirror_dirty
        assert await fake_redis.exists(store.queue_key()) == 0

    async def test_a_failed_rebuild_leaves_the_mirror_stale(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """@_guild_op turns a Redis failure into False; the flag must outlive it
        so the next song start still replaces the list rather than LPOPing it."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 5)])
        gq.note_mirror_write(landed=False, retired=True)

        async def _down(*_a: Any, **_k: Any) -> bool:
            return False

        with patch.object(store, "rebuild_queue", new=_down):
            await gq.shuffle()
        assert gq.mirror_dirty

    async def test_a_removal_over_a_stale_mirror_rebuilds_instead_of_lremming(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """One LREM out of a list that is already one entry ahead leaves the
        stale head in place, so the shortcut's precondition — the survivors are
        exactly the list minus the removed — is false."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 21)])
        await fake_redis.lpush(store.queue_key(), b"stale-head")
        gq.note_mirror_write(landed=False, retired=True)
        calls: list[str] = []
        for name in ("rebuild_queue", "remove_queue_entries"):
            original = getattr(store, name)

            def spy(*args: Any, _n: str = name, _o: Any = original, **kw: Any) -> Any:
                calls.append(_n)
                return _o(*args, **kw)

            setattr(store, name, spy)

        await remove_by(gq, "https://yt.com/v=7")

        assert calls == ["rebuild_queue"]
        assert not gq.mirror_dirty
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_the_next_put_repairs_a_missed_retirement(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        """One flag, two sources: a start transaction whose LPOP did not land is
        repaired by the next enqueue as well as by the next song start."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 5)])
        await fake_redis.lpush(store.queue_key(), b"stale-head")
        gq.note_mirror_write(landed=False, retired=True)
        calls = _spy_mirror_calls(store)

        await gq.put([_qobj(5, mock_author)])

        assert calls == ["rebuild_queue"]
        assert not gq.mirror_dirty
        await _assert_mirror_matches(gq, fake_redis, store)


class TestMirrorWriteChoice:
    """Which Redis write a mutation picks. A rebuild costs the same whether it
    drops one entry or fifty, so a small -remove takes the LREM path instead —
    but only a removal may, because LREM says the survivors kept their order."""

    async def test_a_small_removal_lrems(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Small in absolute terms AND against the survivors. The crossover is a
        COUNT — LREM is O(position), so N of them cost O(N x depth) against a
        rebuild's O(depth) and the depth cancels — while the share clause keeps the
        shortcut off queues too shallow for it to win anything."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 8)])
        calls = _spy_mirror_calls(store)

        await remove_by(gq, "https://yt.com/v=3")

        assert calls == ["remove_queue_entries"]

    async def test_exactly_the_cap_still_takes_the_shortcut(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The boundary the constant names. Tests either side of it leave `<=` and
        `<` indistinguishable, and this is a measured crossover a maintainer is
        expected to move — an off-by-one sends a qualifying removal to the rebuild
        and no test notices."""
        album = "https://open.spotify.com/album/exact"
        survivors = [_qobj(900 + n, mock_author) for n in range(_LREM_MAX_ENTRIES * 5)]
        await gq.put(
            [
                QueueObject(
                    webpage_url=f"https://yt.com/v={n}",
                    title=f"T{n}",
                    requester=mock_author,
                    user_input=album,
                )
                for n in range(_LREM_MAX_ENTRIES)
            ]
            + survivors
        )
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, album)

        assert len(outcome.positions) == _LREM_MAX_ENTRIES
        assert calls == ["remove_queue_entries"]

    async def test_a_large_removal_rebuilds(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Past the threshold the per-LREM scans overtake one rewrite."""
        album = "https://open.spotify.com/album/big"
        await gq.put(
            [
                QueueObject(
                    webpage_url=f"https://yt.com/v={n}",
                    title=f"T{n}",
                    requester=mock_author,
                    user_input=album,
                )
                for n in range(_LREM_MAX_ENTRIES + 1)
            ]
            # A survivor, or the queue empties and DELETE wins before the
            # threshold is ever consulted.
            + [_qobj(999, mock_author)]
        )
        calls = _spy_mirror_calls(store)

        outcome = await remove_by(gq, album)

        assert len(outcome.positions) == _LREM_MAX_ENTRIES + 1
        assert calls == ["rebuild_queue"]

    async def test_removing_everything_deletes_the_key(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Not an LREM of each: an empty list must not be left behind for the next
        restore to find, and DELETE is one round trip rather than n."""
        album = "https://open.spotify.com/album/abc123"
        await gq.put([replace(_qobj(n, mock_author), user_input=album) for n in (1, 2)])
        calls = _spy_mirror_calls(store)

        await remove_by(gq, album)

        assert calls == ["delete_queue"]

    async def test_a_short_lrem_falls_through_to_the_rebuild(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """The mirror can lose entries with nothing raising — an evicted key (it
        is TTL'd, so volatile-lru may take it), a swallowed write. Editing it in
        place would leave it short forever, since every later removal takes the
        same path; the rebuild restates the whole list from memory."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 8)])
        await fake_redis.delete(store.queue_key())
        calls = _spy_mirror_calls(store)

        await remove_by(gq, "https://yt.com/v=3")

        assert calls == ["remove_queue_entries", "rebuild_queue"]
        assert len(await fake_redis.lrange(store.queue_key(), 0, -1)) == 6

    async def test_shuffle_always_rebuilds(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """LREM cannot express a reorder — it removes, and shuffle removes nothing.
        Passing it a `removed` set here would silently leave Redis in the old
        order while memory held the new one."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 6)])
        calls = _spy_mirror_calls(store)

        await gq.shuffle()

        assert calls == ["rebuild_queue"]


class TestRemoveWithInFlightDequeue:
    async def test_in_flight_head_survives_and_positions_match_embed(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        items = [_qobj(n, mock_author) for n in range(1, 6)]
        await gq.put(items)
        in_flight = await gq.get()  # items[0]

        outcome = await remove_by(gq, items[2].webpage_url)

        # The queue embed numbers display items from 1 with the in-flight
        # head included, so items[2] shows as #3.
        assert outcome.positions == [3]
        assert outcome.removed == [items[2]]
        display = gq.display_items()
        assert display[0] is in_flight
        assert display == [in_flight, items[1], items[3], items[4]]
        assert gq.qsize() == 3
        redis_items = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert parse_queue_entry(redis_items[0]) == SongQueueEntry.from_queue_object(
            queue_object(in_flight)
        )

        async with gq.commit_dequeue(gq.generation) as committed:
            assert committed is True
        await store.pop_queue()
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_in_flight_head_never_removed_even_on_url_match(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """Removing the resolving/starting song is -skip's job: a URL match
        against the in-flight head removes only pending duplicates."""
        a1 = _qobj(1, mock_author)
        a_dup = _qobj(1, mock_author)  # same URL, still pending
        b = _qobj(2, mock_author)
        await gq.put([a1, a_dup, b])
        in_flight = await gq.get()
        assert in_flight is a1

        outcome = await remove_by(gq, a1.webpage_url)

        assert outcome.positions == [2]  # only the pending duplicate
        # The head is committed to play, so it is not among the removed items
        # either — a flush over `removed` must never record a song still playing.
        assert outcome.removed == [a_dup]
        assert gq.display_items() == [a1, b]
        assert gq.qsize() == 1


# ── put vs clear mutual exclusion ─────────────────────────────────────────────


class TestPutClearMutualExclusion:
    async def test_clear_cannot_interleave_between_puts_memory_and_redis_writes(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """put() suspends at its Redis push; a concurrent clear() must block
        on the mutex instead of draining at that point — otherwise the push
        lands after clear's DEL and resurrects the entry as a ghost that the
        next dequeue would LPOP instead of its own."""
        release = asyncio.Event()
        original_push = store.push_queue

        async def gated_push(entry: Any) -> None:
            await release.wait()
            await original_push(entry)

        with patch.object(store, "push_queue", new=gated_push):
            put_task = asyncio.create_task(gq.put([_qobj(1, mock_author)]))
            await asyncio.sleep(0)  # put reaches the gated push, holding the mutex
            clear_task = asyncio.create_task(gq.clear())
            await asyncio.sleep(0)
            assert not clear_task.done()  # blocked on the mutex, not interleaved
            release.set()
            await put_task
            cleared = await clear_task

        assert [queue_object(i).title for i in cleared] == ["Song 1"]
        assert gq.qsize() == 0
        assert gq.display_items() == []
        assert await fake_redis.lrange(store.queue_key(), 0, -1) == []


class TestAMirrorWriteCutShort:
    """put() appends the deque and then awaits the mirror, so a cancellation
    between them leaves the Redis list short of what memory holds. Nothing
    repairs it in place — the queue records that the list is untrustworthy and
    the next enqueue rebuilds it."""

    async def test_a_cancelled_push_marks_the_list_stale(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """The 5s place bound against a Redis that accepts and then stalls. The
        song is queued and playable; only its Redis leg is unknown."""
        await _stall_one_put(gq, store, _qobj(1, mock_author))

        assert gq.mirror_dirty
        assert gq.display_size() == 1
        assert await fake_redis.llen(store.queue_key()) == 0

    async def test_the_next_put_rebuilds_instead_of_appending(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """An RPUSH onto a list of the wrong shape preserves the difference, and a
        later dequeue's LPOP then retires an entry that is not its own."""
        await _stall_one_put(gq, store, _qobj(1, mock_author))
        calls = _spy_mirror_calls(store)

        await gq.put([_qobj(2, mock_author)])

        assert calls == ["rebuild_queue"]
        assert not gq.mirror_dirty
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_clean_queue_still_appends(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The repair is the exception. Routing every append through the rebuild
        turns an O(1) RPUSH into a full serialize under the mutex on every -play."""
        calls = _spy_mirror_calls(store)

        await gq.put([_qobj(1, mock_author)])

        assert calls == []

    async def test_a_rebuild_that_did_not_land_stays_stale(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """@_guild_op swallows a Redis failure and returns the default, so the
        repair's own write can fail silently. Clearing the flag on a rebuild that
        never happened is worse than never having set it: the next put appends
        onto the same wrong list and nothing tries again."""
        await _stall_one_put(gq, store, _qobj(1, mock_author))

        async def _refused(*_a: Any, **_k: Any) -> bool:
            return False

        store.rebuild_queue = _refused
        await gq.put([_qobj(2, mock_author)])

        assert gq.mirror_dirty

    async def test_put_front_repairs_the_same_way(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """Its LPUSH branch is an append too, and it is the one -play --next and
        every interjection take."""
        await _stall_one_put(gq, store, _qobj(1, mock_author))
        calls = _spy_mirror_calls(store)

        await gq.put_front([_qobj(2, mock_author)])

        assert calls == ["rebuild_queue"]
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_cancelled_front_push_marks_it_too(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        stall = asyncio.Event()

        async def _hang(*_a: Any, **_k: Any) -> bool:
            await stall.wait()
            return True

        store.push_queue_front = _hang
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await gq.put_front([_qobj(1, mock_author)])

        assert gq.mirror_dirty

    async def test_a_cancelled_clear_marks_it_too(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """Empty means DELETE, and that write can be cut short like any other. The
        list still holds every entry -clear thought it dropped, so an unmarked
        queue RPUSHes the next -play onto them and the following restore hands the
        guild back the queue it just cleared."""
        await gq.put([_qobj(n, mock_author) for n in (1, 2)])
        stall = asyncio.Event()

        async def _hang(*_a: Any, **_k: Any) -> bool:
            await stall.wait()
            raise AssertionError("unreachable: the wait never returns")

        store.delete_queue = _hang
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await gq.clear()

        assert gq.mirror_dirty
        assert await fake_redis.llen(store.queue_key()) == 2  # nothing was dropped

        await gq.put([_qobj(3, mock_author)])
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_the_lrem_shortcut_is_refused_while_stale(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        """LREM asserts the survivors kept their order. A list that is already a
        different shape has no order to keep, so the one removal small enough for
        the shortcut has to take the rebuild instead."""
        await gq.put([_qobj(n, mock_author) for n in range(1, 8)])
        await _stall_one_put(gq, store, _qobj(8, mock_author))
        calls = _spy_mirror_calls(store)

        await remove_by(gq, "https://yt.com/v=2")

        assert calls == ["rebuild_queue"]
        await _assert_mirror_matches(gq, fake_redis, store)


# ── Generation counter (stream preemption) ────────────────────────────────────


class TestCommitDequeueHoldsTheMutexAcrossTheWrite:
    """The commit and the LPOP that retires its entry settle under one mutex hold.

    Without that, a put_front() reads `_cursor == 0` between them, takes the LPUSH
    branch, and prepends ahead of the entry the pending LPOP removes — so the LPOP
    eats the inserted song, and memory and Redis drift by one until the next
    rebuild."""

    async def test_a_put_front_cannot_land_between_the_commit_and_the_lpop(
        self,
        gq: GuildQueue,
        fake_redis: aioredis.Redis,
        store: GuildRedisStore,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.get()  # the loop claims the head and resolves it
        generation = gq.generation
        interjected = _qobj(2, mock_author)

        async with gq.commit_dequeue(generation) as committed:
            assert committed
            # an interjection, scheduled into the window the hold has to close.
            racer = asyncio.create_task(gq.put_front([interjected]))
            await asyncio.sleep(0)
            assert not racer.done(), (
                "put_front got in before the LPOP — the mutex is not held "
                "across the body"
            )
            await store.pop_queue()  # the start transaction's server-side LPOP

        await racer

        assert [queue_object(i).webpage_url for i in gq.display_items()] == [
            "https://yt.com/v=2"
        ]
        await _assert_mirror_matches(gq, fake_redis, store)

    async def test_a_refused_commit_still_releases_the_mutex(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        """The refusal path exits through the same `async with`, so a queue cleared
        mid-resolve leaves the mutex free — every later enqueue and the teardown's
        own writes park on it otherwise."""
        await gq.put([_qobj(1, mock_author)])
        await gq.get()
        stale = gq.generation
        await gq.clear()

        async with gq.commit_dequeue(stale) as committed:
            assert committed is False

        assert not gq._mutex.locked()
        assert await gq.put([_qobj(2, mock_author)]) is not None


class TestCommitDequeueUnwinds:
    """The body is no longer trivial — it carries vc.play(), an assert and the
    store dispatch — and a stranded asyncio.Lock has no timeout, so every later
    put/put_front/clear/shuffle/remove for that guild would park forever."""

    async def test_a_raising_body_releases_the_mutex(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.get()

        with pytest.raises(RuntimeError):
            async with gq.commit_dequeue(gq.generation) as committed:
                assert committed is True
                raise RuntimeError("vc.play blew up inside the hold")

        assert not gq._mutex.locked()
        await gq.put([_qobj(2, mock_author)])

    async def test_a_cancelled_body_releases_the_mutex(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        await gq.get()
        inside = asyncio.Event()

        async def _hold() -> None:
            async with gq.commit_dequeue(gq.generation):
                inside.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(_hold())
        await inside.wait()
        assert gq._mutex.locked()

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert task.cancelled()
        assert not gq._mutex.locked()
        await gq.put([_qobj(2, mock_author)])


class TestGenerationCounter:
    async def test_starts_at_zero(self, gq: GuildQueue) -> None:
        assert gq.generation == 0

    async def test_clear_bumps_generation(
        self, gq: GuildQueue, mock_author: MagicMock
    ) -> None:
        await gq.put([_qobj(1, mock_author)])
        gen = gq.generation
        await gq.clear()
        assert gq.generation == gen + 1


class TestItemLabelNamesEveryItem:
    """The Songs field exists because one argument can now take out a whole
    playlist and there is no undo. An unresolved item used to be a YTSource with
    no `.title` at all, which rendered every Spotify-playlist track as `?` — the
    exact case the field was added for, and the one the -remove help advertises."""

    def test_a_resolved_song_uses_its_title(self, mock_author: MagicMock) -> None:
        item = QueueObject(
            webpage_url="https://yt.com/v=1", title="Real Title", requester=mock_author
        )
        assert item_label(item) == "Real Title"

    def test_an_unresolved_item_uses_its_search_text(self) -> None:
        assert item_label(unresolved("Artist - Song")) == "Artist - Song"

    def test_an_unresolved_track_that_carries_a_title_uses_it(self) -> None:
        item = unresolved("DNA. Kendrick Lamar", title="DNA.")
        assert item_label(item) == "DNA."

    def test_an_item_with_no_title_at_all_is_named(
        self, mock_author: MagicMock
    ) -> None:
        assert (
            item_label(
                QueueObject(
                    webpage_url="https://yt.com/v=2", title="", requester=mock_author
                )
            )
            == "?"
        )


class TestASwallowedAppendMarksTheMirrorStale:
    """The append legs are @_guild_op-wrapped, so a Redis failure there neither
    raises nor returns anything the caller can read. The _mirror_write guard sees
    only cancellations; a swallowed RPUSH is the far more common way this mirror
    goes short, and unmarked it never repairs: the next put appends onto a list
    already missing an entry, and the next dequeue LPOPs a song it did not
    dequeue — a restart then restores a queue offset by that many songs."""

    async def test_a_swallowed_rpush_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        async def _refused(*_a: Any, **_k: Any) -> bool:
            return False

        store.push_queue = _refused
        await gq.put([_qobj(1, mock_author)])

        assert gq.mirror_dirty

    async def test_a_swallowed_batch_push_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        async def _refused(*_a: Any, **_k: Any) -> bool:
            return False

        store.push_queue_batch = _refused
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)], batch=True)

        assert gq.mirror_dirty

    async def test_one_refused_push_of_several_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Per-entry RPUSHes: the mirror is wrong if ANY of them was swallowed."""
        original = store.push_queue
        calls = 0

        async def _second_fails(entry: Any) -> bool:
            nonlocal calls
            calls += 1
            if calls == 2:
                return False
            return await original(entry)

        store.push_queue = _second_fails
        await gq.put([_qobj(1, mock_author), _qobj(2, mock_author)])

        assert gq.mirror_dirty

    async def test_a_swallowed_front_push_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """Worse than the tail case: the in-memory legs end up ahead of Redis at the
        HEAD, so the next commit-time LPOP retires another song's entry."""

        async def _refused(*_a: Any, **_k: Any) -> bool:
            return False

        store.push_queue_front = _refused
        await gq.put_front([_qobj(1, mock_author)])

        assert gq.mirror_dirty

    async def test_a_push_that_landed_leaves_it_clean(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The flag means the list is KNOWN to differ — a rebuild on every enqueue
        is what setting it unconditionally would cost."""
        await gq.put([_qobj(1, mock_author)])

        assert not gq.mirror_dirty

    async def test_a_swallowed_delete_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        """The DELETE leg reads a landed bool already, but nothing drove it: a
        -clear whose DELETE was swallowed leaves the old list in Redis, the next
        -play RPUSHes onto it, and the next restore hands the guild back the queue
        it cleared."""
        await gq.put([_qobj(1, mock_author)])
        assert not gq.mirror_dirty

        async def _refused(*_a: Any, **_k: Any) -> bool:
            return False

        store.delete_queue = _refused
        await gq.clear()

        assert gq.mirror_dirty


class TestACutShortLremMarksTheMirrorStale:
    """The LREM shortcut was the one mirror write outside _mirror_write(): a
    cancellation there leaves the deque short by N and the list short by fewer,
    with nothing to tell the next enqueue that appending preserves the difference."""

    async def test_a_cancelled_lrem_marks_it(
        self, gq: GuildQueue, store: GuildRedisStore, mock_author: MagicMock
    ) -> None:
        # Enough survivors that the LREM shortcut is taken at all: one dropped
        # entry may not exceed one in five (_LREM_MAX_SHARE).
        await gq.put([_qobj(i, mock_author) for i in range(8)])
        assert not gq.mirror_dirty

        async def _cancelled(*_a: Any, **_k: Any) -> int:
            raise asyncio.CancelledError

        store.remove_queue_entries = _cancelled

        with pytest.raises(asyncio.CancelledError):
            await remove_by(gq, "https://yt.com/v=1")

        assert gq.mirror_dirty


class TestTheQueueKeyOutlivesALongSession:
    """queue_ttl_probe.py as a regression. A guild playing one long queue writes
    nothing else to the queue key, so only its song starts keep it alive; without
    that the list lapsed while memory played on, and a later -play's RPUSH was
    LPOPed by the next start."""

    async def test_a_queue_played_past_its_enqueue_ttl_keeps_its_list(
        self,
        gq: GuildQueue,
        store: GuildRedisStore,
        fake_redis: aioredis.Redis,
        mock_author: MagicMock,
    ) -> None:
        await gq.put([_qobj(n, mock_author) for n in range(1, 6)], batch=True)
        for _ in range(3):
            # Most of a day since the enqueue, with no queue write in between.
            await fake_redis.expire(store.queue_key(), 600)
            item = gq.get_nowait()
            assert isinstance(item, QueueObject)
            async with gq.commit_dequeue(gq.generation) as committed:
                assert committed
                landed = await store.pop_queue_and_start_song(
                    SongQueueEntry.from_queue_object(item), 1000.0
                )
                gq.note_mirror_write(landed=landed, retired=True)
            assert await fake_redis.ttl(store.queue_key()) == GUILD_TTL

        await gq.put([_qobj(9, mock_author)], batch=True)

        stored = await fake_redis.lrange(store.queue_key(), 0, -1)
        assert stored == [entry.to_redis() for entry in gq.mirror_entries()]
        assert len(stored) == 3
