"""
GuildQueue — all queue state and every queue operation for one guild.

A guild's queue is ONE deque and a cursor into it (I1–I6 in
docs/ARCHITECTURE.md#queue-invariant):

  _items[:_cursor]   claimed by a consumer, not yet settled ("in flight")
  _items[_cursor:]   pending
  _wake              set iff something is pending (I3, _sync_wake owns it)
  Redis guild:{id}:queue    persisted mirror of the is_persisted() subset (I4)

The cursor is the boundary rather than a per-item flag because Redis retires
entries by LPOP, so in-flight items are a PREFIX (I6). Every mirror-touching
mutation (put, put_front, clear, shuffle, remove, finish_failed_dequeue) holds
one bulk-mutation mutex across its memory AND mirror writes; commit_dequeue
extends that hold over the caller's Redis write. clear() invalidates in-flight
work through the generation counter and the cursor reset alone.

qsize() is PENDING (len - cursor); display_size() is pending PLUS in-flight (len).

Not known here: stream prefetch (MusicPlayer settles its prefetch task before
clear()/shuffle(), and before remove() when the head it claimed matches), embeds and ETA math (built over display_items()/
peek_next()), and the state hash (crash recovery hands this class ready-made
entries via SongQueueEntry.from_crashed_state).
"""

import asyncio
import contextlib
import functools
import random
import re
import sys
from collections import deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from itertools import islice
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Final, Literal, Optional, Union

import discord

from src.guild_state import SongQueueEntry
from src.redis_client import GuildRedisStore
from src.sources import (
    SOUNDCLOUD_PHONE_HOST,
    is_youtube_host,
    ParsedSource,
    SpotifySource,
    URLSource,
    UnsupportedSpotifyLinkError,
    YTSource,
    collection_noun,
    is_link,
    is_mix,
    parse_input,
    unwrap,
)
from src.util import get_logger, near_flag
from src.queue_item import NpCard, QueueObject, SearchAsk

log = get_logger(__name__)


# Where pipelined LREMs cost more than rewriting the list. `LREM key 1 <blob>` is
# O(position), so N of them cost O(N x depth) against a rebuild's O(depth): the
# crossover is a COUNT, and the LREMs share one MULTI/EXEC that serves nobody
# else. See docs/ARCHITECTURE.md#queue-operations.
_LREM_MAX_ENTRIES = 16

# Entries serialized and RPUSHed per round trip by a bulk put. Serialization measured
# ~2.1ms per thousand at ~540 bytes an entry, which is how long each chunk holds the
# event loop; the RPUSH between chunks is what yields it.
_PUT_CHUNK = 1000

# Shallow queues rebuild instead: below ~80 survivors a rewrite is under 1ms.
_LREM_MAX_SHARE = 5


class ShuffleOutcome(Enum):
    SHUFFLED = auto()
    TOO_FEW_SONGS = auto()  # fewer than 4 queued items — nothing was mutated


class RemoveMode(StrEnum):
    """How a removal matched, for the reply to explain itself with. Declaration
    order is the PRECEDENCE: a removal takes the candidates that reach the best
    tier any candidate reached, and nothing below it, which is what stops a song
    link from emptying the collection it names. See
    docs/ARCHITECTURE.md#remove-matching."""

    ORIGIN = "origin"  # what the user typed, as they typed it
    ITEM_IN_COLLECTION = "item_in_collection"  # one song of a collection it names
    COLLECTION = "collection"  # every item a collection link queued
    ITEM = "item"  # that song, wherever it was queued from


_TIER_RANK: Final = {tier: rank for rank, tier in enumerate(RemoveMode)}


def best_tier(tiers: Iterable[Optional[RemoveMode]]) -> Optional[RemoveMode]:
    """The strongest tier any candidate reached, or None when none matched. Every
    candidate is scored before anything is removed — the playing song, a claimed
    one and an in-flight request included — so one of those keeps a weaker tier
    from firing."""
    return min(
        (tier for tier in tiers if tier is not None),
        key=_TIER_RANK.__getitem__,
        default=None,
    )


@functools.lru_cache(maxsize=512)
def _normalize(s: str) -> str:
    """Collapse whitespace and casefold anything that is not a link. Links keep
    their case: a casefolded Spotify base62 id would match a different playlist.
    A link is unwrapped first, because -play takes one wrapped in Discord's markup
    and the wrapper is still on the origin this matches against.

    Cached because the scan calls it once per item and a collection's items all
    carry one `user_input` — the same interned string 10,000 times, whose hash
    Python already has."""
    s = " ".join(s.split())
    link = unwrap(s)
    if is_link(link):
        return link
    return s.strip("<>").casefold()


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoveNeedle:
    """One `-remove` argument, parsed once: `text` as the user typed it with
    Discord's wrappers off, `folded` under the queue's fold, and the two ids the
    link named — `""` each for a search, or for a link that names neither.

    Built by remove_matcher(); the callers only score with it."""

    text: str
    folded: str
    source_id: str = ""
    collection_id: str = ""
    # What kind of link it is, for the reply to name and the span to count.
    kind: URLSource = URLSource.SEARCH
    # What the replies call the collection this needle names: "playlist", "album"
    # or "Mix". Empty when it names none.
    noun: str = ""

    def tier_of(self, item: QueueObject) -> Optional[RemoveMode]:
        """The best tier `item` reaches, or None. Scored for every candidate,
        including the ones that can never be removed."""
        if not self.text:
            # An unresolved search may carry no URL at all, which an empty needle
            # would match as "" and take out every collection track.
            return None
        origin = item.user_input
        if origin is not None and _normalize(origin) == self.folded:
            return RemoveMode.ORIGIN
        if self.source_id:
            if (
                self.collection_id
                and item.collection_id == self.collection_id
                and self._names(item)
            ):
                return RemoveMode.ITEM_IN_COLLECTION
            # No fall-through to COLLECTION: a link naming a song means that song,
            # whichever list it also names.
            if self._names(item):
                return RemoveMode.ITEM
        elif self.collection_id and item.collection_id == self.collection_id:
            return RemoveMode.COLLECTION
        # The link a listing shows for a track it could not identify by id — an
        # unstamped entry, or a site whose canonical URL is nothing like the input.
        if item.webpage_url == self.text:
            return RemoveMode.ITEM
        return None

    def tier_of_ask(
        self, query: str, source: Optional[ParsedSource]
    ) -> Optional[RemoveMode]:
        """The best tier a `-play` still resolving reaches, scored off what was
        typed and the parse of it. Never ITEM_IN_COLLECTION: what the request will
        insert is exactly what it has not resolved yet. COLLECTION only for a
        needle that names a list alone, and ITEM only for a request that names one
        item and no collection — so one song's link never drops a playlist that is
        still loading."""
        if not self.text:
            return None
        if _normalize(query) == self.folded:
            return RemoveMode.ORIGIN
        if source is None:
            return None
        if not self.source_id:
            if self.collection_id and source.collection_id == self.collection_id:
                return RemoveMode.COLLECTION
            return None
        if not source.collection_id and source.source_id == self.source_id:
            return RemoveMode.ITEM
        return None

    def _names(self, item: QueueObject) -> bool:
        """Whether this needle's `source_id` is what `item` was asked for or what
        it plays as. `played_id` parses a URL, so it is read only for an item whose
        URL holds the id at all: at 10,000 items that is a substring test each,
        not a parse each."""
        if item.source_id == self.source_id:
            return True
        return self.source_id in item.webpage_url and item.played_id == self.source_id


# ── The argument grammar, beside the matcher it feeds ─────────────────────────
# `-play`'s equivalent lives with its own domain in play_placement.py; the
# command body keeps the replies.
POS_FLAG: Final[str] = "--pos"

# ASCII digits only, and short: str.isdigit() accepts "²", which int() rejects, and
# int() refuses a string past 4,300 digits. Anything past the rows shown is refused
# later, by the queue's own length.
_POSITION_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]{1,6}")


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoveArgs:
    """How `-remove` reads its argument. Both None: the argument is a needle.
    `positions` follows a leading `--pos`, empty when the flag carried anything but
    positive integers; `dash_typo` names the flag a misspelt leading token meant."""

    positions: Optional[tuple[int, ...]] = None
    dash_typo: Optional[str] = None


def split_remove_args(argument: str) -> RemoveArgs:
    """Split a leading `--pos` off `-remove`'s argument, the way split_play_args
    splits `-play`'s flags. Only the first token counts, so text after a needle is
    still part of it. Repeated positions count once, in the order given.

    Commas separate as well as spaces, and a position may keep its `#`: every
    reply this command sends prints positions as `#3, #5`, so that is the form a
    user copies back."""
    parts = argument.split()
    head = parts[0].lower() if parts else ""
    if head == POS_FLAG:
        tokens = [
            t.removeprefix("#") for token in parts[1:] for t in token.split(",") if t
        ]
        if tokens and all(_POSITION_RE.fullmatch(t) and int(t) > 0 for t in tokens):
            return RemoveArgs(positions=tuple(dict.fromkeys(int(t) for t in tokens)))
        return RemoveArgs(positions=())
    return RemoveArgs(dash_typo=near_flag(head, (POS_FLAG,)))


def as_position(text: str) -> Optional[int]:
    """The queue position a bare needle could have meant, or None. A number is a
    SEARCH to `-remove`, and a search for "3" matches nothing in almost any queue,
    so the reply offers `--pos` instead."""
    return int(text) if _POSITION_RE.fullmatch(text) and int(text) > 0 else None


def _needle_kind(source: ParsedSource) -> URLSource:
    """Which service the needle names, for the reply's wording alone. `YTSource`
    carries it; the other two are one service each.

    A YouTube SUBDOMAIN — the `m.` link a phone copies, `music.` — and
    SoundCloud's phone host parse as ordinary links, since only `youtube.com`,
    `youtu.be` and `soundcloud.com` are routed as their service. The reply still
    names the service, because that is what the person pasted."""
    if isinstance(source, YTSource):
        if source.stype is URLSource.OTHER and is_youtube_host(source.query_source):
            return URLSource.YOUTUBE
        if source.stype is URLSource.OTHER and (
            source.query_source == SOUNDCLOUD_PHONE_HOST
        ):
            return URLSource.SOUNDCLOUD
        return source.stype
    if isinstance(source, SpotifySource):
        return URLSource.SPOTIFY
    return URLSource.SOUNDCLOUD


def _collection_noun(source: ParsedSource, collection_id: str) -> str:
    """What to call the collection this needle names, or "" for a needle that
    names none. A YouTube Mix is a Mix: yt-dlp walks it window by window, and
    calling it a playlist would promise a list nobody can see the end of."""
    if not collection_id:
        return ""
    if isinstance(source, YTSource) and is_mix(collection_id):
        return "Mix"
    return collection_noun(source)


def remove_matcher(
    needle: str, *, target: Optional[ParsedSource] = None
) -> RemoveNeedle:
    """Parse one `-remove` argument, once, into what every candidate is scored
    against. A link contributes the ids it names; anything else is text, and text
    reaches ORIGIN alone. A Spotify link the parser refuses keeps its text, so a
    re-paste of it still matches what it queued.

    `target` is what a short link leads to (short_links.resolve_needle): its ids
    are what the needle names, while the text stays what was typed, so the paste
    still matches at ORIGIN."""
    # The link out of the markup a message wraps one in, as -play reads it: the
    # ids come from the link itself, and the literal leg compares it exactly.
    collapsed = " ".join(needle.split())
    link = unwrap(collapsed)
    folded = _normalize(collapsed)
    if not is_link(link):
        return RemoveNeedle(text=collapsed.strip("<>"), folded=folded)
    if target is not None:
        collection_id = target.collection_id
        return RemoveNeedle(
            text=link,
            folded=folded,
            source_id=target.source_id,
            collection_id=collection_id,
            kind=_needle_kind(target),
            noun=_collection_noun(target, collection_id),
        )
    try:
        source = parse_input(link)
    except UnsupportedSpotifyLinkError:
        # A Spotify link the parser will not use names nothing, but its text is
        # still what someone typed: ORIGIN, and the literal leg, remain.
        return RemoveNeedle(text=link, folded=folded, kind=URLSource.SPOTIFY)
    collection_id = source.collection_id
    return RemoveNeedle(
        text=link,
        folded=folded,
        source_id=source.source_id,
        collection_id=collection_id,
        kind=_needle_kind(source),
        noun=_collection_noun(source, collection_id),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoveOutcome:
    """What remove() took out. The positions are what the command reports; the
    items are returned because a removed entry may be a played song whose only
    remaining record is the queue object, and a resume tail among them holds the only
    pointer to its fragment's frozen card (MusicPlayer._flush_played and
    _dispose_orphaned_cards)."""

    removed: list[QueueObject]
    positions: list[int]  # 1-indexed, as the queue embed numbers them
    # The tier the removal ran at; None when nothing was removed.
    mode: Optional[RemoveMode] = None
    # What matched at that tier and could not be removed, for the reply to point
    # at -skip: the song playing, or one a consumer has claimed.
    blocked: Optional[Literal["playing", "claimed"]] = None
    # Items of the needle's collection still queued after an ITEM_IN_COLLECTION
    # removal — what the reply offers the collection link for.
    collection_left: int = 0
    # Whether the prefetch was settled for this removal, for telemetry.
    prefetch_settled: bool = False
    # By position only: asked-for positions a consumer holds (never removed), and
    # positions past the end of the queue (which remove nothing at all).
    starting: tuple[int, ...] = ()
    missing: tuple[int, ...] = ()
    # The item at remove_positions' `through`, read in the same hold.
    target: Optional[QueueObject] = None
    # How long the queue was when `missing` was decided, under the mutex. The
    # reply quotes it rather than re-reading: between the removal and the send a
    # `-play` can land, and a size read after it would contradict the refusal.
    size: int = 0


def _to_entry(item: QueueObject) -> SongQueueEntry:
    """Live queue item → at-rest entry for the Redis mirror. One shape for every
    item: one still waiting to resolve writes its term under `ytsearch` and is
    restored unresolved. See docs/ARCHITECTURE.md#one-queue-item."""
    return SongQueueEntry.from_queue_object(item)


def item_label(item: QueueObject) -> str:
    """What to call a queued item in a reply: its title, or — for a search the
    walk gave no name for — the term it resolves through."""
    return item.title or item.search.removeprefix("ytsearch:") or "?"


def is_persisted(item: Optional[QueueObject]) -> bool:
    """True when the item has a matching entry on the Redis list — its dequeue
    must be mirrored with an LPOP, and rebuilds may write it back. Only the
    crash-recovered "current song" is persisted=False (its LPOP committed in the
    run that crashed). None counts as persisted — see redis_pop_for."""
    return item.persisted if item is not None else True


def is_restart_of(item: Optional[QueueObject], webpage_url: str) -> bool:
    """Whether `item` is a -restart copy of the song at `webpage_url`."""
    return (
        item is not None
        and item.is_restart
        and bool(webpage_url)
        and item.webpage_url == webpage_url
    )


async def _nothing_to_settle() -> None:
    """The default `settle` of GuildQueue.remove and remove_positions, awaited
    inside their mutex hold before the queue is read. MusicPlayer passes one that
    hands its prefetch's claim back when the removal wants that song, so it
    decides against the queue the removal is about to change."""


class GuildQueue:
    """Every queue operation the bot can perform. Mirror-touching methods degrade
    gracefully when the store is None or a store call fails (GuildRedisStore logs
    and never raises) — the in-memory queue keeps working."""

    __slots__ = (
        "_guild",
        "_store",
        "_items",
        "_cursor",
        "_wake",
        "_mutex",
        "_generation",
        "_mirror_dirty",
        "_listed",
        "_mirror_written",
        "_user_lookup",
    )

    def __init__(
        self,
        guild: discord.Guild,
        store: Optional[GuildRedisStore],
        *,
        user_lookup: Optional[Callable[[int], Optional[discord.User]]] = None,
    ) -> None:
        self._guild = guild
        self._store = store
        # Bot.get_user: the second leg _rehydrate resolves a requester through, so
        # a restored entry queued by someone who has left this guild keeps their
        # name. None for a queue built without a bot to ask.
        self._user_lookup = user_lookup
        # _items[:_cursor] claimed but unsettled, _items[_cursor:] pending.
        self._items: deque[QueueObject] = deque()
        self._cursor = 0
        self._wake = asyncio.Event()
        self._mutex = asyncio.Lock()
        self._generation = 0
        # True while the Redis list is known to differ from the deque: an LPOP that
        # did not land, or a mirror write cut short. Cleared by the next write that
        # replaces the list: a rebuild, a DELETE, or the next song start.
        self._mirror_dirty = False
        # The entry the list holds for an item requeue_front() or replace_item()
        # swapped in, which serializes differently from it. Keyed on the item,
        # which hashes by identity.
        self._listed: dict[QueueObject, SongQueueEntry] = {}
        # The objects mirror_entries() serialized for the song start's rebuild,
        # so note_mirror_write drops the records of exactly those once that write
        # lands. Replaced by the next mirror_entries().
        self._mirror_written: list[QueueObject] = []

    @contextlib.contextmanager
    def _mirror_write(self) -> Iterator[None]:
        """Mark the list stale unless the write inside finishes. The deque is
        mutated before these awaits, so a cancellation leaves the list short of
        memory, and an unmarked list lets a later dequeue LPOP an entry it did
        not dequeue."""
        try:
            yield
        except BaseException:
            self._mirror_dirty = True
            raise

    # ── Wake discipline ───────────────────────────────────────────────────────

    def _sync_wake(self) -> None:
        """Restore I3, as its only writer. A stale set does not degrade:
        Event.wait() returns without yielding when already set, so get()'s wait
        loop loses its suspension point and the whole event loop stops."""
        if self._cursor < len(self._items):
            self._wake.set()
        else:
            self._wake.clear()

    # ── Consumption (playback loop + prefetch task) ───────────────────────────

    async def get(self) -> QueueObject:
        """Claim the next pending item, waiting for one if the queue is drained.
        `while`, never `if`: Event.wait() wakes EVERY waiter and the prefetch's
        get_nowait() is a second consumer. No await between claim and return."""
        while self._cursor >= len(self._items):
            await self._wake.wait()
        item = self._items[self._cursor]
        self._cursor += 1
        self._sync_wake()
        return item

    def get_nowait(self) -> QueueObject:
        """Raises asyncio.QueueEmpty — the prefetch task relies on that."""
        if self._cursor >= len(self._items):
            raise asyncio.QueueEmpty
        item = self._items[self._cursor]
        self._cursor += 1
        self._sync_wake()
        return item

    def requeue_front(self, item: QueueObject) -> None:
        """Give a claim back: the cursor steps back and the item is pending again;
        the mirror never moved. `item` may be the RESOLVED form of what was
        claimed and replaces it, keeping the claimed item's entry as its own mirror
        entry (_mirror_entry). Index 0 is the only claimed slot there is: the
        prefetch's requeue always lands before loop() can take a second claim.
        Synchronous: the prefetch's CancelledError handler calls it."""
        # Guarded: unguarded, _cursor == 0 goes negative and the write clobbers
        # the TAIL.
        if self._cursor > 0:
            self._cursor -= 1
            claimed = self._items[0]
            if item is not claimed:
                self._listed[item] = self._mirror_entry(claimed)
                self._listed.pop(claimed, None)
            self._items[0] = item
        self._sync_wake()

    def replace_item(self, item: QueueObject, new: QueueObject) -> bool:
        """Swap `new` into the slot `item` holds, pending or claimed, and carry the
        slot's mirror record with it: the list keeps the bytes it holds for `item`
        until the next rebuild, so an LREM and the claimed-entry guard keep
        matching through the record while the live object differs. False when
        `item` is no longer held, and nothing moves."""
        for index, held in enumerate(self._items):
            if held is item:
                if new is not item:
                    entry = self._mirror_entry(item)
                    self._listed.pop(item, None)
                    self._listed[new] = entry
                    self._items[index] = new
                return True
        return False

    def empty(self) -> bool:
        return self._cursor >= len(self._items)

    def claim_outstanding(self) -> bool:
        """Is a consumer holding an item it has not settled yet? True across the
        prefetch's claim and loop()'s own (from taking the prefetch result until
        commit_dequeue()), when `_prefetch_task` is None and `current_song` unset."""
        return self._cursor > 0

    def qsize(self) -> int:
        """PENDING only — what is still waiting to be claimed."""
        return len(self._items) - self._cursor

    def display_size(self) -> int:
        """Pending PLUS in-flight — what a new arrival waits behind. NOT qsize():
        this is the sole input to play_history.queue_position, and a claimed
        item is still ahead of an arrival."""
        return len(self._items)

    @property
    def generation(self) -> int:
        """Monotonic counter of queue invalidations, bumped by clear(). A dequeue
        captures it beside its claim and hands it to commit_dequeue(), which
        refuses across a bump."""
        return self._generation

    # ── Enqueue ───────────────────────────────────────────────────────────────

    async def put(
        self,
        items: Sequence[QueueObject],
        *,
        batch: bool = False,
    ) -> list[QueueObject]:
        """Enqueue on the deque, then the mirror, under the bulk-mutation mutex:
        a clear()/shuffle() interleaving while the pushes suspend would rebuild
        the mirror before they land, leaving ghosts the next dequeue LPOPs.
        batch=True pushes _PUT_CHUNK entries per round trip (bulk playlist)."""
        async with self._mutex:
            queued = list(items)
            self._items.extend(queued)
            self._sync_wake()
            if self._store is None or not queued:
                return queued
            if self._mirror_dirty:
                # Repair, not append: an RPUSH onto a list of the wrong shape
                # preserves the difference. The rebuild IS this put's mirror write.
                await self._write_mirror(self._items)
                return queued
            # A persisted=False entry written here would never be LPOPed at its
            # dequeue (redis_pop_for skips them), leaving the mirror an entry ahead.
            persisted = [item for item in queued if is_persisted(item)]
            if not persisted:
                return queued
            with self._mirror_write():
                if batch:
                    # In chunks, each its own round trip, under the one mutex hold:
                    # a failed chunk stops the rest and marks the mirror for rebuild.
                    landed = True
                    for start in range(0, len(persisted), _PUT_CHUNK):
                        chunk = persisted[start : start + _PUT_CHUNK]
                        entries = [_to_entry(item) for item in chunk]
                        if not await self._store.push_queue_batch(entries):
                            landed = False
                            break
                else:
                    entries = [_to_entry(item) for item in persisted]
                    landed = True
                    for entry in entries:
                        if not await self._store.push_queue(entry):
                            landed = False
            # A swallowed RPUSH is the common way this mirror goes short: the context
            # manager above sees only a cancellation, so the flag rides the return.
            self._mirror_dirty = not landed
            return queued

    async def put_front(
        self, items: Sequence[QueueObject], *, unpark: bool = False
    ) -> list[QueueObject]:
        """Insert items at the front — the interjection path. An in-flight head
        (dequeued but uncommitted) stays AHEAD of them and forces the rebuild
        path: its Redis entry still sits at the list head awaiting a commit-time
        LPOP, so an LPUSH in front of it would make that LPOP eat the new head.
        Reachable: _interject_flow's outcome-is-None fallback calls this with the
        prefetch's claim still open.

        `unpark` deletes the song Redis parks in the transaction that writes these
        items, for an insert carrying that song's resume tail. A write with no
        persisted entry carries no tail, so it leaves the park."""
        if not items:
            return []
        async with self._mutex:
            new_items = list(items)
            # Inserting at _cursor IS inserting behind the in-flight head.
            # reversed(), or a multi-track insert lands backwards.
            for item in reversed(new_items):
                self._items.insert(self._cursor, item)
            self._sync_wake()

            if self._cursor or self._mirror_dirty:
                await self._write_mirror(self._items, unpark=unpark)
            elif self._store is not None:
                # An LPUSH of just the new items, not a replacement — so not
                # _write_mirror's job. Only with no in-flight head.
                entries = [_to_entry(s) for s in new_items if is_persisted(s)]
                if entries:
                    with self._mirror_write():
                        landed = await self._store.push_queue_front(
                            entries, unpark=unpark
                        )
                    self._mirror_dirty = not landed
            return new_items

    # ── Bulk operations ───────────────────────────────────────────────────────
    # Callers with a prefetch task (MusicPlayer) settle it before any of these that
    # must reach the head it claimed: its CancelledError handler's requeue_front()
    # must land before the drain, or the item is stranded. A COMPLETED prefetch is
    # an in-flight head.

    async def clear(self) -> list[QueueObject]:
        """Empty the queue, returning everything on it — claimed prefix included,
        because the caller records these and disposes of a parked resume tail's
        frozen card (MusicPlayer._flush_played / _dispose_orphaned_cards). Bumps
        the generation and resets the cursor under the mutex: a claim the loop
        took before this captured the old value and is refused by
        commit_dequeue(); a prefetch's claim commits under the current value and
        is refused because nothing is claimed at cursor 0. The DEL is inside the
        mutex too, or a concurrent put()'s pushes land between the drain and the
        DEL and are wiped."""
        async with self._mutex:
            self._generation += 1
            cleared_items = list(self._items)
            self._items.clear()
            self._listed.clear()
            self._cursor = 0
            self._sync_wake()
            # An emptied deque means DELETE in _write_mirror, which also records
            # whether the write landed.
            await self._write_mirror(self._items)
        return cleared_items

    async def shuffle(self) -> ShuffleOutcome:
        """Shuffle the pending items in place under one continuous mutex hold, so
        the loop never sees a mid-shuffle empty queue. A claimed item keeps its
        position."""
        async with self._mutex:
            # display_size() — the number -queue shows — counted inside the lock:
            # a clear() or remove() completing during acquire leaves nothing.
            if self.display_size() < 4:
                return ShuffleOutcome.TOO_FEW_SONGS
            # A list round-trip because deque has no slicing.
            head = list(islice(self._items, 0, self._cursor))
            tail = list(islice(self._items, self._cursor, None))
            random.shuffle(tail)
            self._items = deque(head + tail)
            self._sync_wake()

            # DELETE when nothing persisted survives: it heals a mirror
            # holding entries memory no longer has.
            if tail:
                await self._write_mirror(self._items)

        return ShuffleOutcome.SHUFFLED

    def best_tier(self, needle: RemoveNeedle) -> Optional[RemoveMode]:
        """The strongest tier anything in this queue reaches — claimed items
        included, which are scored and never removed, so the song starting now
        keeps a weaker tier from firing. Synchronous, so nothing is queued between
        the score and the removal it decides."""
        return best_tier(needle.tier_of(item) for item in self._items)

    async def remove(
        self,
        needle: RemoveNeedle,
        tier: RemoveMode,
        *,
        settle: Callable[[], Awaitable[None]] = _nothing_to_settle,
    ) -> RemoveOutcome:
        """Remove every pending item `needle` matches AT `tier` — the tier the
        caller scored over every candidate, so an item queued since that score is
        judged by the same rule. Returns the removed items with their 1-indexed
        positions as the queue embed shows them. An in-flight dequeue is never
        removed (stopping it is -skip's job) but still occupies a display
        position. `settle` runs under the mutex before the queue is read: see
        _nothing_to_settle."""
        picked: list[tuple[int, QueueObject]] = []
        kept: list[QueueObject] = []
        blocked = False

        async with self._mutex:
            await settle()
            # The position contract: the embed numbers every item from 1 including
            # the in-flight head, so a pending item sits at _cursor + 1 and up.
            for pos, item in enumerate(self._items, start=1):
                matched = needle.tier_of(item) is tier
                if pos <= self._cursor:
                    blocked = blocked or matched
                    kept.append(item)
                    continue
                if matched:
                    picked.append((pos, item))
                else:
                    kept.append(item)

            # Still counted after the removal, for the reply that offers the
            # collection link: the tracks this song's link left behind.
            collection_left = (
                sum(
                    1
                    for item in kept
                    if item.collection_id and item.collection_id == needle.collection_id
                )
                if tier is RemoveMode.ITEM_IN_COLLECTION
                else 0
            )

            if not picked:
                return RemoveOutcome(
                    removed=[],
                    positions=[],
                    mode=None,
                    blocked="claimed" if blocked else None,
                    collection_left=collection_left,
                )
            await self._remove_picked(picked, kept)

        return RemoveOutcome(
            removed=[item for _, item in picked],
            positions=[pos for pos, _ in picked],
            mode=tier,
            blocked="claimed" if blocked else None,
            collection_left=collection_left,
        )

    async def remove_positions(
        self,
        positions: Sequence[int],
        *,
        settle: Callable[[], Awaitable[None]] = _nothing_to_settle,
        through: Optional[int] = None,
    ) -> RemoveOutcome:
        """Remove the items at these 1-indexed display positions. Every position is
        read from the same state under the mutex, so removing one cannot shift
        another. A claimed position is kept and reported in `starting`; any
        position past the end removes nothing and is reported in `missing`.
        `through` must exist too but is not removed: `-jump`'s target, judged in
        the same state as what it clears. `settle` runs under the mutex before the
        positions are read: see _nothing_to_settle."""
        asked = {*positions, *(() if through is None else (through,))}
        async with self._mutex:
            await settle()
            missing = tuple(sorted(p for p in asked if p > len(self._items)))
            if missing:
                return RemoveOutcome(
                    removed=[],
                    positions=[],
                    missing=missing,
                    size=len(self._items),
                )
            target = None if through is None else self._items[through - 1]
            wanted = set(positions)
            starting = tuple(sorted(p for p in wanted if p <= self._cursor))
            picked = [
                (pos, item)
                for pos, item in enumerate(self._items, start=1)
                if pos in wanted and pos > self._cursor
            ]
            if picked:
                await self._remove_picked(picked)
        return RemoveOutcome(
            removed=[item for _, item in picked],
            positions=[pos for pos, _ in picked],
            starting=starting,
            target=target,
        )

    async def _remove_picked(
        self,
        picked: Sequence[tuple[int, QueueObject]],
        kept: Optional[Sequence[QueueObject]] = None,
    ) -> None:
        """Take these (position, item) pairs, all pending, out of the deque and the
        mirror, inside the caller's mutex hold.

        `kept` is the survivors in order, for a caller that already walked the deque
        to choose `picked`: at 10,000 items the walk IS the cost, and walking twice
        holds the event loop for twice as long under the mutex."""
        removed = [item for _, item in picked]
        if kept is None:
            dropped = {pos for pos, _ in picked}
            kept = [
                item
                for pos, item in enumerate(self._items, start=1)
                if pos not in dropped
            ]
        self._items = deque(kept)
        self._sync_wake()  # cursor unchanged — nothing before it can move
        try:
            await self._write_mirror(self._items, removed=removed)
        finally:
            # After the write, which LREMs by these records.
            for item in removed:
                self._listed.pop(item, None)

    # ── Crash recovery ────────────────────────────────────────────────────────

    async def restore_crashed(
        self,
        entry: SongQueueEntry,
        *,
        requester_fallback: Union[discord.Member, discord.User, None],
    ) -> bool:
        """Re-queue the crash-recovered "current song" at the front, in memory
        only: persisted=False, since its LPOP already committed. Inserted at the
        cursor so the claimed items stay a prefix. False when no requester
        resolves; the caller still clears the crashed-song state."""
        item = self._rehydrate(entry, requester_fallback=requester_fallback)
        if item is None:
            return False
        self._items.insert(self._cursor, item)
        self._sync_wake()
        return True

    async def restore_entries(
        self,
        entries: Sequence[SongQueueEntry],
        *,
        requester_fallback: Union[discord.Member, discord.User, None] = None,
        unreadable: int = 0,
    ) -> int:
        """Re-queue persisted entries after a restart, in order, in memory only
        (they are already on the Redis list). Returns the number restored and
        reports it on one unconditional INFO line, which names `unreadable`
        beside the count so the restore is read against the list it came off.

        An entry nobody can be found for is dropped and counted in a warning.
        `unreadable` is how many list entries the snapshot could not parse; they
        were dropped before reaching here. Either kind of drop marks the mirror
        stale so the shorter queue is written back for good.
        `requester_fallback` is the caller's last resort, ahead of the guild
        owner, for an entry whose requester id no longer resolves to a member
        or to a cached user."""
        count = 0
        dropped = 0
        for entry in entries:
            item = self._rehydrate(entry, requester_fallback=requester_fallback)
            if item is None:
                dropped += 1
                continue
            self._items.append(item)
            count += 1
        if dropped or unreadable:
            # The list keeps a dropped entry at its position and memory does not,
            # so a commit-time LPOP would retire its neighbour. The flag routes
            # the next enqueue and the next song start through a rebuild instead.
            self._mirror_dirty = True
        if dropped:
            log.warning(
                f"dropped {dropped} restored queue "
                f"{'entry' if dropped == 1 else 'entries'} with no resolvable "
                f"requester in guild {self._guild.id}; the Redis list still holds "
                "them until the next mirror rebuild"
            )
        # Unconditional, an empty restore included: a restart that restored
        # nothing is a fact, not an absence of one. The unreadable count rides
        # along so the number is read against the list it came off.
        summary = f"Restored {count} queued songs for guild {self._guild.id}"
        if unreadable:
            summary += f", past {unreadable} the snapshot could not read"
        log.info(summary)
        self._sync_wake()
        return count

    # ── Display data (embed/ETA builders live in MusicPlayer) ─────────────────

    def display_items(self) -> list[QueueObject]:
        """Snapshot of the queued items in display order."""
        return list(self._items)

    def display_index(self, item: QueueObject) -> Optional[int]:
        """The 1-based display position of `item`, by IDENTITY, or None when it is
        no longer queued. Scans the deque rather than a copy of it."""
        for index, queued in enumerate(self._items, 1):
            if queued is item:
                return index
        return None

    def claimed_head(self) -> Optional[QueueObject]:
        """The item a consumer holds at the head, or None when nothing is claimed."""
        return self._items[0] if self._cursor else None

    def peek_next(self) -> Optional[QueueObject]:
        return self._items[0] if self._items else None

    def has_resume_tail(self, webpage_url: str) -> bool:
        """True when the queue carries the resume tail an interjection left for
        `webpage_url`: that entry and the live song are the SAME play, so depth
        counts must count them once. Matches on URL, so a tail parked by an
        EARLIER play of the same song answers True too; its one caller
        (MusicPlayer.enqueue_depth) accepts the under-count."""
        return any(
            item.is_resume and item.webpage_url == webpage_url for item in self._items
        )

    def resume_tail_depth(self) -> int:
        """How many parked plays wait behind the song that just cut the line: 1 is
        a plain interjection, 2+ a stack. Counts every pending tail past the claimed
        prefix (`--now` takes a whole playlist, so tails are not adjacent) — plays,
        not fragments. O(len(_items)), once per interjection."""
        return sum(
            1 for item in islice(self._items, self._cursor + 1, None) if item.is_resume
        )

    # ── Playback-loop dequeue bookkeeping ─────────────────────────────────────

    # Settle through commit_dequeue() or finish_failed_dequeue(), never
    # try_release() alone: those two carry the mirror leg with them.

    def try_release(self) -> bool:
        """Settle one claim: drop the head and step the cursor back, so what was
        pending stays pending. False means nothing was claimed — what a clear()
        during the resolve leaves behind — and both callers make that no-op
        correct: commit_dequeue() refuses a commit taken before a clear(), and
        finish_failed_dequeue() gates its LPOP on this value. Guarded rather
        than raising: a negative cursor eats a PENDING item on the next release
        (I1)."""
        if self._cursor == 0:
            return False
        self._listed.pop(self._items.popleft(), None)
        self._cursor -= 1
        self._sync_wake()
        return True

    async def finish_failed_dequeue(
        self,
        item: Optional[QueueObject],
        *,
        context: str = "dequeue",
        persisted: Optional[bool] = None,
    ) -> None:
        """Settle a claim for an item that will never play, on both legs. The
        mutex spans the settle and the LPOP so a bulk mutation cannot rebuild the
        mirror between them. The LPOP is GATED on the settle: nothing claimed
        means a clear() already retired this item, so the mirror holds only what
        was queued afterwards. `persisted` overrides what `item` says about
        itself — see redis_pop_for.

        A cancel while waiting for the mutex gives the claim back, as a cancelled
        prefetch does: neither leg has moved, and the canceller (-remove, a front
        insert) needs the item pending. One after the settle marks the list stale."""
        try:
            await self._mutex.acquire()
        except asyncio.CancelledError:
            if self._cursor:
                self.requeue_front(self._items[0])
            raise
        try:
            if not self.try_release():
                log.warning(
                    f"song_queue was empty on {context} in guild {self._guild.id}; "
                    "leaving the mirror alone"
                )
                return
            with self._mirror_write():
                landed = await self.redis_pop_for(item, persisted=persisted)
            # Never cleared here: an LPOP that lands on a stale list leaves it stale.
            if not landed:
                self._mirror_dirty = True
        finally:
            self._mutex.release()

    @contextlib.asynccontextmanager
    async def commit_dequeue(self, generation: int) -> AsyncGenerator[bool]:
        """Settle the claim for a song about to play, with the bulk mutex held
        across the caller's own Redis write. Yields False when the queue was
        cleared since the claim: discard the song (its FFmpeg cleanup stays
        caller-side, outside the hold). `generation` is the value captured
        beside the claim; a prefetched claim passes the current value and is
        refused by the cursor reset instead. Keep the body to ONE bounded Redis
        write and never touch Discord in it (a stalled write holds the mutex
        until it times out); vc.play() belongs inside or after the commit, never
        before.
        See docs/ARCHITECTURE.md#queue-operations."""
        async with self._mutex:
            if generation != self._generation:
                yield False
                return
            yield self.try_release()

    @property
    def mirror_dirty(self) -> bool:
        """True while the Redis list is known to differ from the deque. The next
        enqueue and the next song start rebuild it rather than append/LPOP; any
        -clear/-shuffle/-remove rebuild clears it in passing."""
        return self._mirror_dirty

    def note_mirror_write(self, *, landed: bool, retired: bool) -> None:
        """Record the start transaction's outcome, from inside commit_dequeue's
        hold. A write that landed leaves the list correct; one that did not,
        while memory dropped an entry, leaves the list one ahead. The start
        rebuilds exactly when the mirror is stale, so a landed write over a stale
        mirror is a rebuild of what mirror_entries() serialized, and the records
        for those objects go with it (_drop_listed)."""
        if landed:
            if self._mirror_dirty:
                self._drop_listed(self._mirror_written)
            self._mirror_written = []
            self._mirror_dirty = False
        elif retired:
            self._mirror_dirty = True

    def mirror_entries(self) -> list[SongQueueEntry]:
        """The persisted subset of the deque, claimed prefix included, in order —
        what a rebuild writes: each live object's own serialization. The objects
        are held for note_mirror_write, which answers for exactly these."""
        self._mirror_written = [s for s in self._items if is_persisted(s)]
        return [_to_entry(s) for s in self._mirror_written]

    async def redis_pop_for(
        self, item: Optional[QueueObject], *, persisted: Optional[bool] = None
    ) -> bool:
        """Mirror one in-memory dequeue to Redis via LPOP — unless the entry was
        never on the list (persisted=False), where an LPOP would delete an
        unrelated, still-queued song. `persisted` is for the playback loop, which
        settles a claim it took as a prefetched YTDL; that claim can be
        unpersisted (a cold-start -play front-inserts ahead of a crash-recovered
        head, so the prefetch takes that head) and item=None defaults to popping.
        Reports whether the list agrees afterwards: nothing to pop is a landed pop."""
        if persisted is None:
            persisted = is_persisted(item)
        if self._store is not None and persisted:
            return await self._store.pop_queue()
        return True

    # ── Internal ──────────────────────────────────────────────────────────────

    async def _write_mirror(
        self,
        items: Sequence[QueueObject],
        *,
        removed: Sequence[QueueObject] = (),
        unpark: bool = False,
    ) -> None:
        """Bring the Redis mirror in line with `items` (the persisted subset, in
        order) by DELETE, LREM or rebuild. Empty means DELETE, not skip, or the
        old list survives for the next restore. persisted=False items are never
        written in.

        `removed` is the LREM shortcut, and only a removal may pass it: LREM
        assumes the survivors kept their order, false for a shuffle or an insert,
        and a stale list (mirror_dirty) has no order to keep. Capped by COUNT
        (_LREM_MAX_ENTRIES) and guarded twice more because LREM matches exact
        bytes: skipped when a removed blob equals a claimed item's (LREM takes the
        head-most copy — the entry awaiting its commit-time LPOP), and falling
        through to the rebuild on a short count. An LREM names each entry as the
        list holds it (_mirror_entry); a rebuild writes every live object's own
        serialization and, once it lands, drops the records of the objects it
        serialized (_drop_listed).

        `unpark` rides the rebuild (put_front). The DELETE writes no entry, so it
        leaves the park."""
        if self._store is None:
            return
        survivors = sum(1 for s in items if is_persisted(s))
        if not survivors:
            with self._mirror_write():
                landed = await self._store.delete_queue()
            self._mirror_dirty = not landed
            return
        # A count, not entries: one -remove of a collection link routinely drops
        # hundreds, and serializing them costs 100x the counting.
        dropped_count = sum(1 for s in removed if is_persisted(s))
        if (
            dropped_count
            and not self._mirror_dirty
            and dropped_count <= _LREM_MAX_ENTRIES
            and dropped_count * _LREM_MAX_SHARE <= survivors
        ):
            dropped = [self._mirror_entry(s) for s in removed if is_persisted(s)]
            dropped_blobs = [entry.to_redis() for entry in dropped]
            if not self._claimed_blobs(dropped_blobs):
                with self._mirror_write():
                    lremmed = await self._store.remove_queue_entries(dropped)
                if lremmed == len(dropped):
                    return
                log.warning(
                    f"queue mirror diverged from memory in guild {self._guild.id}; "
                    "rebuilding instead of removing"
                )
        written = [s for s in items if is_persisted(s)]
        with self._mirror_write():
            landed = await self._store.rebuild_queue(
                [_to_entry(s) for s in written], unpark=unpark
            )
        # Only a rebuild that landed answers for the whole list; one that did not
        # leaves it as unknown as before, and the next enqueue tries again.
        self._mirror_dirty = not landed
        if landed:
            self._drop_listed(written)

    def holds(self, item: QueueObject) -> bool:
        """Whether this exact object is on the deque, claimed prefix included: the
        caller is asking about the object it just inserted."""
        return any(held is item for held in self._items)

    def _mirror_entry(self, item: QueueObject) -> SongQueueEntry:
        """The entry the list holds for `item`: its own serialization, or, for an
        item requeue_front() or replace_item() swapped in, the entry of what it
        replaced. Every write that must match the list byte for byte (an LREM, the
        claimed-entry guard) serializes through here; a rebuild writes the live
        objects instead and drops the records it answered for (_drop_listed)."""
        listed = self._listed.get(item)
        return listed if listed is not None else _to_entry(item)

    def _drop_listed(self, written: Sequence[QueueObject]) -> None:
        """Drop the swap records of the objects a landed rebuild serialized: the
        list holds their own bytes now. Both rebuild legs serialize before their
        await and land after it, so a swap in that window keeps its record — the
        bytes on the list are still the ones it replaced."""
        for item in written:
            self._listed.pop(item, None)

    def _claimed_blobs(self, dropped_blobs: Sequence[bytes]) -> bool:
        """True when any entry about to be LREMed serializes exactly like a
        CLAIMED item's — the entry awaiting its commit-time LPOP."""
        if not self._cursor:
            return False
        claimed = {
            self._mirror_entry(s).to_redis()
            for s in islice(self._items, 0, self._cursor)
            if is_persisted(s)
        }
        return any(blob in claimed for blob in dropped_blobs)

    def _rehydrate(
        self,
        entry: SongQueueEntry,
        *,
        requester_fallback: Union[discord.Member, discord.User, None] = None,
    ) -> Optional[QueueObject]:
        """At-rest entry → live queue item, the one construction path for
        everything coming back from Redis. Every item needs a requester: the
        persisted ID as a member of this guild, else that ID's cached user (a
        member who left keeps their plays and their searches under one
        requester), else requester_fallback, else guild.owner, else the entry is
        dropped. The player passes `_last_author` there, which is the bot member
        on a cold start and the author of whichever command ran most recently
        once one has — an attribution, not a claim about who queued the song."""
        requester: Union[discord.Member, discord.User, None] = None
        if entry.requester_id is not None:
            requester = self._guild.get_member(entry.requester_id)
            if requester is None and self._user_lookup is not None:
                requester = self._user_lookup(entry.requester_id)
        if requester is None:
            requester = (
                requester_fallback
                if requester_fallback is not None
                else self._guild.owner
            )
        if requester is None:
            return None
        # Interned: a restored 10,000-track playlist repeats one collection id, one
        # pasted link and one query source, and json.loads hands each row its own copy.
        collection_id = sys.intern(entry.collection_id)
        user_input = (
            sys.intern(entry.user_input) if entry.user_input is not None else None
        )
        query_source = sys.intern(entry.query_source)
        return QueueObject(
            webpage_url=entry.webpage_url,
            title=entry.title,
            requester=requester,
            ts=entry.ts,
            user_input=user_input,
            duration=entry.duration,
            uploader=entry.uploader,
            thumbnail=entry.thumbnail,
            persisted=entry.persisted,
            interjected=entry.interjected,
            is_resume=entry.is_resume,
            start_paused=entry.start_paused,
            queued_at=entry.queued_at,
            queue_position=entry.queue_position,
            query_source=query_source,
            source_id=entry.source_id,
            collection_id=collection_id,
            played_at=entry.played_at,
            # The card by its ids alone: a live Message cannot survive a
            # restart, so a rehydrated tail can only delete a dedicated card.
            # No message id means no card.
            np_card=(
                NpCard(
                    message_id=entry.np_message_id,
                    channel_id=entry.np_channel_id,
                    dedicated=entry.np_dedicated,
                )
                if entry.np_message_id
                else None
            ),
            # Non-empty for an item that had not resolved: without it the item
            # comes back looking resolved, pointed at the page the walk named,
            # and the stream attempt fails on it.
            search=entry.search,
            isrc=entry.isrc,
            resolved_from=(
                SearchAsk(
                    term=entry.resolved_term,
                    isrc=entry.resolved_isrc,
                    secs=entry.resolved_secs,
                )
                if entry.resolved_term
                else None
            ),
        )
