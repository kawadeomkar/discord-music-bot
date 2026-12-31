import asyncio
import contextlib
import time
from dataclasses import dataclass, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Optional,
    Union,
    cast,
)
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence

import async_timeout
import discord
from discord.ext import commands

import redis.asyncio as aioredis

from opentelemetry import trace
from opentelemetry.context import Context

from src import config
from src.guild_history import GuildHistory
from src.guild_queue import (
    GuildQueue,
    RemoveMode,
    RemoveNeedle,
    RemoveOutcome,
    ShuffleOutcome,
    best_tier,
    is_persisted,
    is_restart_of,
    item_label,
)
from src.guild_state import (
    DEFAULT_VOLUME,
    DEFAULT_IDLE_TIMEOUT_SECS,
    ConfigField,
    GuildConfig,
    HistoryEntry,
    LoudnessMode,
    NowPlayingData,
    SongQueueEntry,
)
from src.redis_client import GuildRedisStore, send_once
from src.settings import WriteMode
from src.telemetry import get_tracer
from src.util import (
    cancel_task,
    spawn_background,
    fmt_duration,
    notice_embed,
    pluralize,
    progress_line,
    record_span_error,
    trace_footer,
    traceparent_context,
    EMBED_TITLE_LIMIT,
    safe_label,
    truncate,
    truncate_embed_title,
    get_logger,
)
from src.queue_rows import (
    ROWS_BUDGET,
    EtaWalk,
    advance_walk,
    discord_time,
    fmt_eta,
    fmt_total_duration,
    queue_rows,
    queue_runtime,
    requester_mention,
)
from src.queue_item import NpCard, NpHostRef, QueueObject
from src.youtube import (
    YTDL,
    ExtractionError,
    invalidate_stream_cache,
    prefetch_warm_slot,
)

if TYPE_CHECKING:
    # A runtime import would close the cycle (musicbot imports MusicPlayer).
    from src.musicbot import MusicBot
    from src.main import MusicBotApp

log = get_logger(__name__)
_tracer = get_tracer(__name__)


# Collapses rapid -pause/-resume toggling into one trailing embed edit + Activity
# refresh.
_PAUSE_DEBOUNCE_SECS = 0.5

# ── interjection ───────────────────────────────────
# Below this many seconds remaining, an interjected song gets no resume entry.
_MIN_RESUME_REMAINING_SECS = 5
# EOF guard for the resume seek (duration metadata is imprecise), matching the
# crash-recovery position cap in _restore_state().
_RESUME_EOF_MARGIN_SECS = 10

# ── Stream retry ─────────────────────────────────
# Plays one song gets before a stream that never opens is reported as a failure.
# Attempt 2 cures a revoked URL in place, attempt 3 walks past a dead format (see
# _blacklist_after). Each attempt drops the cache entry and re-extracts, so a dead
# song costs ~4.5s per attempt. See docs/ARCHITECTURE.md#stream-retry-ladder.
_STREAM_PLAY_ATTEMPTS = 3

# Consecutive songs that may burn their whole budget before retries are withdrawn.
# Systemic failure — PO-token enforcement, a flagged IP — fails every song alike, and
# the budget then buys only dead air. Any song that produces audio resets this.
_STREAM_FAILURE_CIRCUIT = 2

# ── Progress-bar finalize ─────────────────
# Tolerance for "this song reached its end", absorbing drift between yt-dlp's
# duration metadata and the real stream length.
_SONG_COMPLETE_MARGIN_SECS = 5

# ── Playback gate ────────────────────────────────
# How long loop() waits for a voice connection before tearing the player down:
# the idle-timeout default.
_PLAYBACK_GATE_TIMEOUT = DEFAULT_IDLE_TIMEOUT_SECS

# Bound on resolving an entry the loop has dequeued, whatever the server's idle
# timeout: that setting bounds only the wait for the entry.
_IN_BAND_RESOLVE_TIMEOUT_SECS = 300.0

# Ceiling on the start transaction, the one Redis write under the queue's bulk
# mutex. Past it the song plays unpersisted and the queue notes its mirror as
# stale (GuildQueue.note_mirror_write).
_START_WRITE_TIMEOUT = 5.0

# Ceiling on the unpark a command sends before it stops the live song. Past it the
# stop goes ahead and the loop deletes the park once the song's `after` runs.
_UNPARK_TIMEOUT_SECS = 1.0

# How often a playing song re-arms the TTL-managed guild keys. A song start
# re-arms them too, so this matters only for one song longer than GUILD_TTL.
_TTL_REARM_SECS = 3600.0

# How long a command waits for wait_for_restore() before giving up and saying so.
# Bounded because a server that accepts the connection then stalls holds each
# restore read for its socket timeout and the pool's retries.
RESTORE_WAIT_SECS = 5.0

# How long a warm -play waits for its restore before reading the ask-time queue
# depth. Short because a timeout here only costs an approximate analytics field.
DEPTH_RESTORE_WAIT_SECS = 1.0


@dataclass(frozen=True, slots=True, kw_only=True)
class PauseContext:
    """Who paused the current song and when, for the paused card's byline.

    Keyed by the song itself, not a flag: the card is rebuilt from whatever the
    voice client holds, and an identity check is what stops one song's byline
    reaching the next. `by` is None for a song the loop parked paused on its own
    (a -playnow tail returning, a crash-recovered head) — nobody asked for that
    pause, so the byline is omitted rather than attributed."""

    song: YTDL
    at: float  # epoch seconds, rendered as a per-viewer Discord timestamp
    by: Optional[Union[discord.User, discord.Member]] = None


@dataclass(frozen=True, slots=True, kw_only=True)
class InterjectOutcome:
    """What MusicPlayer.interject() did — everything `-play --now` needs for its
    confirmation wording."""

    interrupted_title: str
    # None → no resume entry (the interrupted song was nearly finished, had no
    # webpage_url to rebuild from, or a -restart copy of it is next).
    resume_position: Optional[int]
    was_paused: bool  # the OBSERVED state when it was interrupted
    # Whether the resume entry comes back PAUSED — distinct from was_paused, since
    # `--now` restores what it interrupted while plain -play brings it back
    # playing. Wording keys off this.
    returns_paused: bool = False
    # A -restart copy of the interrupted song was next: it plays after this from
    # 0:00, and resume_position is None.
    restart_pending: bool = False

    @property
    def resume_position_str(self) -> str:
        return fmt_duration(self.resume_position or 0)


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamFailure:
    """Why a song's stream failed to resolve, captured at the failure point so the
    skip notice can name the cause and the trace carrying the full exception."""

    detail: str  # "<ExceptionType>: <message>"
    trace_id: str  # 32-hex OTel trace id, or "unavailable" when no span is active


def _reached_end(song: YTDL) -> bool:
    """Did this song play through to its end — the only case where the bar finalizes
    to 100%? Answered by position, not cause, so it covers -skip, interjection and a
    mid-song stream death. No known duration → False."""
    if song.duration_secs <= 0:
        return False
    return song.position_secs >= song.duration_secs - _SONG_COMPLETE_MARGIN_SECS


def _clock(secs: float) -> str:
    """A progress_line label for a playing song's position and duration."""
    return fmt_duration(int(secs))


# Discord rejects an empty embed field value (400), which fails the entire
# send/edit. Anything that can legitimately be missing goes through here.
_FIELD_PLACEHOLDER = "—"


# Nothing bounds a yt-dlp uploader string; a field over 1024 characters is a 400,
# and every embed of a message shares one 6000-char budget with the response the
# NP block is prepended to.
_FIELD_VALUE_MAX = 200
# Same budget, for the one queue line the "Up next" embed renders.
_NEXT_UP_TITLE_MAX = 200

# The card's title says which state the song is in. One definition each, because
# the paused card below it renders the paused one too and the two sit in the same
# message — a drifted copy would read as two different songs.
_NOW_PLAYING_TITLE_PREFIX = "Now playing: "
_PAUSED_TITLE_PREFIX = "⏸️ Paused: "


def _field_value(value: str) -> str:
    return truncate(value, _FIELD_VALUE_MAX) if value else _FIELD_PLACEHOLDER


def _build_now_playing_base_embed(
    *,
    title: str,
    description: str,
    webpage_url: str,
    uploader: str,
    views: str,
    likes: str,
    abr: str,
    asr: str,
    acodec: str,
    thumbnail: str,
) -> discord.Embed:
    """Shared field layout for the live (YTDL-backed) and recovered
    (NowPlayingData-backed) now-playing embeds. Duration is not a field (the bar or
    the description carries it), nor is the URL (the title links to it). Any value
    can be blank, hence _field_value on every one."""
    title = truncate_embed_title(title)
    embed = (
        discord.Embed(
            title=title,
            url=webpage_url,
            description=description,
            color=discord.Color.green(),
        )
        .add_field(name="Channel", value=_field_value(uploader))
        .add_field(name="Views", value=_field_value(views))
        .add_field(name="Likes", value=_field_value(likes))
        .set_footer(text=f"Avg Bitrate: {abr} | Avg Sampling: {asr} | Acodec: {acodec}")
    )
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    return embed


def _link_stream_provenance(span: trace.Span, song: YTDL) -> None:
    """Link this song's trace to the extraction that minted its stream URL (stamped
    on the cache entry by _cache_stream). A URL extracted in band is already in this
    trace and links to nothing. See docs/ARCHITECTURE.md#observability."""
    ctx = traceparent_context(song.data.get("traceparent", ""))
    if ctx is None or ctx.trace_id == span.get_span_context().trace_id:
        return
    span.add_link(ctx, {"link.kind": "stream_extraction"})


class MusicPlayer:
    __slots__ = (
        "bot",
        "_guild",
        "_channel",
        "_last_author",
        "_cog",
        "current_song",
        "_playback_span",
        "play_next",
        "queue",
        "play_message",
        "history",
        "volume",
        "loudness",
        "_player",
        "_prefetch_task",
        "_prefetched_head",
        "store",
        "_restore_task",
        "_restore_complete",
        "_restore_read_failed",
        "_retired",
        "_stopped_deliberately",
        "_song_started",
        "_playback_gate",
        "_playback_holds",
        "_background_tasks",
        "_progress_task",
        "_heartbeat_task",
        "_np_last_rendered",
        "_np_last_id",
        "_np_host_message",
        "_np_host_own_embeds",
        "_np_host_dedicated",
        "_np_edit_lock",
        "_pause_debounce_task",
        "_pause_context",
        "_skip_history_for",
        "_pending_resume_tail",
        "_retire_np_for",
        "_restart_of",
        "_consecutive_dead_songs",
        "_ended_song",
        "_last_stream_error",
    )

    bot: commands.Bot
    _guild: discord.Guild
    _channel: discord.TextChannel
    _last_author: Optional[Union[discord.User, discord.Member]]
    _cog: MusicBot
    current_song: Optional[YTDL]
    _playback_span: Optional[trace.Span]
    play_next: asyncio.Event
    queue: GuildQueue
    play_message: Optional[discord.Embed]
    history: GuildHistory
    volume: float
    _player: Optional[asyncio.Task]
    # Parameterized, unlike its siblings: _neutralize_prefetch reads fields off
    # this task's result, and a bare Task makes result() Any — so a field YTDL
    # does not carry would raise at runtime with pyright reporting nothing.
    _prefetch_task: Optional[asyncio.Task[Optional[YTDL]]]
    _prefetched_head: Optional[tuple[QueueObject, QueueObject]]
    store: Optional[GuildRedisStore]
    _restore_task: Optional[asyncio.Task]
    _restore_complete: asyncio.Event
    _restore_read_failed: bool
    _retired: bool
    _stopped_deliberately: bool
    _playback_gate: asyncio.Event
    _playback_holds: int
    _background_tasks: set[asyncio.Task[Any]]
    _progress_task: Optional[asyncio.Task]
    _heartbeat_task: Optional[asyncio.Task]
    # Last payload pushed and the host it went to, for the no-op-edit guard in
    # _push_np_edit. Compared only for equality; Embed.to_dict() is a TypedDict
    # and list is invariant, so the element type stays Any.
    _np_last_rendered: Optional[list[Any]]
    _np_last_id: Optional[int]
    _np_host_message: Optional[discord.Message]
    _np_host_own_embeds: list[discord.Embed]
    _np_host_dedicated: bool
    _np_edit_lock: asyncio.Lock
    _pause_debounce_task: Optional[asyncio.Task]
    _pause_context: Optional[PauseContext]
    _skip_history_for: Optional[YTDL]
    _pending_resume_tail: Optional[QueueObject]
    _retire_np_for: Optional[YTDL]
    _restart_of: Optional[trace.SpanContext]
    _consecutive_dead_songs: int
    _ended_song: Optional[YTDL]
    _last_stream_error: Optional[StreamFailure]

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        channel: discord.TextChannel,
        cog: MusicBot,
        redis: Optional[aioredis.Redis] = None,
    ) -> None:
        self.bot = bot
        self._guild = guild
        self._channel = channel
        # Nullable: guild.me is None until the member cache fills and guild.owner
        # can be uncached; discord.py's stub declares Guild.me as Member and hides
        # that. from_context()/set_context() overwrite it before any command path
        # reads it, and the restore hands it to the queue as its last resort for
        # an entry whose own requester id resolves to nobody.
        self._last_author: Optional[Union[discord.User, discord.Member]] = (
            guild.me or guild.owner
        )
        self._cog = cog

        # Live-song state. _playback_span is the playing song's trace, read by every
        # NP-block render (docs/ARCHITECTURE.md#debug-footer-seams); _last_stream_error
        # is set by _stream_source() on a failed resolve and read by the loop's skip
        # notice.
        self.current_song: Optional[YTDL] = None
        self._playback_span: Optional[trace.Span] = None
        self._last_stream_error: Optional[StreamFailure] = None
        self.play_next = asyncio.Event()
        self.play_message: Optional[discord.Embed] = None
        self.volume = DEFAULT_VOLUME
        # OFF until a restore says otherwise: a guild that never chose plays
        # filterless, and bit-copied.
        self.loudness = LoudnessMode.OFF

        self.store = (
            GuildRedisStore(redis, self._guild.id) if redis is not None else None
        )
        self.queue = GuildQueue(guild, self.store, user_lookup=bot.get_user)
        # Only the DRAINER is wired in: history writes nudge it, nothing here reads
        # Postgres back. It lives on the app, present exactly when
        # HISTORY_ARCHIVE_ENABLED, so a None drainer wires the None notify
        # GuildHistory's constructor demands be explicit. The cast is a runtime no-op.
        app = cast("MusicBotApp", bot)
        self.history = GuildHistory(
            self.store,
            on_outbox_push=(
                app.history_drainer.notify if app.history_drainer is not None else None
            ),
        )

        # Tasks. _prefetch_task stays parameterized: _neutralize_prefetch reads
        # fields off its result, and a bare Task makes result() Any.
        self._player: Optional[asyncio.Task] = None
        self._prefetch_task: Optional[asyncio.Task[Optional[YTDL]]] = None
        # (the entry the prefetch claimed, what it resolved to): the queue keeps the
        # claimed lazy entry until loop() settles it. See _displayed().
        self._prefetched_head: Optional[tuple[QueueObject, QueueObject]] = None
        self._restore_task: Optional[asyncio.Task] = None
        self._progress_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._pause_debounce_task: Optional[asyncio.Task] = None
        self._background_tasks: set[asyncio.Task[Any]] = set()

        # Restore: the event loop() waits on before its first dequeue, and whether
        # the restore could not READ the store (an empty queue is then "unknown",
        # not "nothing was saved").
        self._restore_complete = asyncio.Event()
        self._restore_read_failed = False
        self._retired = False
        # Set by whoever calls vc.stop() on the live song, cleared at each vc.play().
        # Zero frames alone cannot tell a stream that never opened from one we stopped
        # before its first frame; this is the half that says which. Also a liveness
        # term: see still_live().
        self._stopped_deliberately = False
        # Whether current_song has reached vc.play(), cleared at each iteration's
        # start. Until then the loop owns the prefetch slot: it fills the slot after
        # its commit, and a commit a clear() refuses never reads it.
        self._song_started = False
        # The gate stays shut until a command establishes a voice connection, so a
        # player built by a command that never connects cannot walk the queue and
        # discard it. holds > 0 while an in-flight command owns the opening.
        self._playback_gate = asyncio.Event()
        self._playback_holds = 0

        # NP host state: the message carrying the block, its own cached embeds that
        # follow it, whether it is a dedicated NP message (deleted on retire) or a
        # command response (strip-edited), and the last payload pushed + its host
        # for _push_np_edit's no-op-edit guard (Embed.to_dict() is a TypedDict and
        # list is invariant, so the element type stays Any).
        self._np_last_rendered: Optional[list[Any]] = None
        self._np_last_id: Optional[int] = None
        self._np_host_message: Optional[discord.Message] = None
        self._np_host_own_embeds: list[discord.Embed] = []
        self._np_host_dedicated: bool = False
        self._np_edit_lock = asyncio.Lock()
        # Who paused the live song and when, for the paused card's byline.
        self._pause_context: Optional[PauseContext] = None

        # Interjection bookkeeping. _skip_history_for is the song interject()
        # stopped with a resume entry pending, so it is recorded once, when its
        # tail finishes — the song's identity, not a flag, because a stale boolean
        # would eat the next song's entry. _pending_resume_tail is that song's
        # resume entry, awaiting the NP-card ids that only exist at the fragment's
        # iteration end; set and cleared wherever _skip_history_for is.
        self._skip_history_for: Optional[YTDL] = None
        self._pending_resume_tail: Optional[QueueObject] = None
        # The song whose NP card the loop retires instead of finalizing. An identity,
        # like _skip_history_for, so a stale marker cannot retire another song's card.
        self._retire_np_for: Optional[YTDL] = None
        # The trace of the play a -restart stopped, linked from the restart's own
        # trace when that starts: one song is one trace, and a restart is two.
        self._restart_of: Optional[trace.SpanContext] = None
        # Songs in a row that spent their whole stream-retry budget; any song that
        # produces audio resets it (see _STREAM_FAILURE_CIRCUIT).
        self._consecutive_dead_songs = 0
        # The song whose playback ended but whose history row is not written yet;
        # keeps the play claimable across the prefetch await — see
        # claim_current_song_for_history.
        self._ended_song: Optional[YTDL] = None

    @classmethod
    def from_context(
        cls,
        bot: commands.Bot,
        ctx: commands.Context,
        redis: Optional[aioredis.Redis] = None,
    ) -> MusicPlayer:
        assert ctx.guild is not None
        assert isinstance(ctx.channel, discord.TextChannel)
        assert ctx.cog is not None
        # ctx.cog is Optional[Cog] to discord.py; MusicBot is the only cog owning
        # the commands that reach here.
        mp = cls(bot, ctx.guild, ctx.channel, cast("MusicBot", ctx.cog), redis=redis)
        mp._last_author = ctx.author
        return mp

    def start(self) -> None:
        """Start the playback loop and, with Redis, the state restore task. The gate
        opens here when the guild already has a CONNECTED voice client
        (restore_guild connects before calling start()); otherwise -join / -play
        open it. A registered client whose handshake never landed does not count:
        the loop's own check is an isinstance, and each song would fail on it."""
        vc = self._guild.voice_client
        if isinstance(vc, discord.VoiceClient) and vc.is_connected():
            self.open_playback_gate()
        if self.store is not None:
            self._restore_task = self.bot.loop.create_task(self._restore_state())
        else:
            # No restore runs — signal now so loop() never waits.
            self._restore_complete.set()
        self._player = self.bot.loop.create_task(self.loop())

    # ── Playback gate ─────────────────────────────────────────────────────────

    def open_playback_gate(self) -> None:
        """Let loop() start consuming the queue. No-op while a hold is
        outstanding — the holder is responsible for the opening."""
        if self._playback_holds == 0:
            self._playback_gate.set()

    @contextlib.asynccontextmanager
    async def defer_playback(self) -> AsyncGenerator[None]:
        """Hold the playback gate shut for the duration of the block: -play's join
        opens the gate the moment the handshake completes, while -play is still
        resolving its input, and the restored head would start in that window. The
        gate opens on the way out even when the block raised."""
        self._playback_holds += 1
        try:
            yield
        finally:
            self._playback_holds -= 1
            if self._playback_holds == 0:
                self.open_playback_gate()

    @property
    def playback_holds(self) -> int:
        """How many commands hold the gate shut. Nonzero means someone else is
        driving this player toward playback and owns the teardown decision."""
        return self._playback_holds

    def can_rejoin_cold(self) -> bool:
        """True in the parked state `-resume`'s rejoin path assumes. Failing it means
        the player outlived its voice client (an eject on_voice_state_update never
        saw), so its legs and gate are untrustworthy: rebuild, don't reuse."""
        return self.current_song is None and not self._playback_gate.is_set()

    @property
    def guild_id(self) -> int:
        return self._guild.id

    @property
    def retired(self) -> bool:
        """True once the cog tore this player down. A -play that bound it before
        the teardown reads this at its insert: a put into a retired player lands
        in the Redis mirror alone, to be resurrected by the next restore."""
        return self._retired

    def mark_retired(self) -> None:
        self._retired = True

    @property
    def restore_read_failed(self) -> bool:
        """True when the last restore could not read the store: an empty queue then
        means "unknown", not "nothing was left"."""
        return self._restore_read_failed

    async def wait_for_restore(self, timeout: Optional[float] = None) -> bool:
        """Block until _restore_state() has finished (or failed); False when
        `timeout` elapsed first. Inserting before the restore has read its snapshot
        double-queues: put_front() LPUSHes the mirror, while restore_entries() is
        in-memory only because its entries are already on that list."""
        if timeout is None:
            await self._restore_complete.wait()
            return True
        try:
            async with async_timeout.timeout(timeout):
                await self._restore_complete.wait()
        except asyncio.TimeoutError:
            return False
        return True

    def set_context(self, ctx: commands.Context) -> None:
        assert isinstance(ctx.channel, discord.TextChannel)
        self._channel = ctx.channel
        self._last_author = ctx.author

    def _queue_eta_seed(self) -> tuple[float, EtaWalk]:
        """Seed state for walking ETAs across queued songs: (now, walk), `now` in
        epoch seconds.
        cumulative_secs starts at the current song's remaining time, counted as the
        Now Playing card's "Estimated finish" counts it, so the next song's ETA is
        that finish; uncertain flags an unknown duration."""
        uncertain = False
        cumulative_secs = 0
        song = self.current_song
        if song is not None:
            secs = getattr(song, "duration_secs", 0)
            if secs:
                cumulative_secs = max(0, secs - int(song.position_secs))
            else:
                uncertain = True
        return time.time(), EtaWalk(
            cumulative_secs=cumulative_secs, uncertain=uncertain
        )

    def _eta_walk_to(self, index: int) -> tuple[float, EtaWalk]:
        """Seed the ETA walk and advance it over every item ahead of 1-based
        `index`. An index past the queue walks all of it — the ETA a song appended
        now would earn."""
        now, walk = self._queue_eta_seed()
        for earlier in self._displayed_items()[: index - 1]:
            walk = advance_walk(walk, earlier)
        return now, walk

    def _displayed(self, item: QueueObject) -> QueueObject:
        """`item` as the cards show it: the song the prefetch resolved it to while
        it is still the queue's head, else itself. A lazy Spotify entry otherwise
        reads "resolving..." until the song starts."""
        head = self._prefetched_head
        if head is not None and item is head[0] and self.queue.peek_next() is item:
            return head[1]
        return item

    def _displayed_items(self) -> list[QueueObject]:
        """display_items() with its head as the cards show it (_displayed)."""
        items = self.queue.display_items()
        if items:
            items[0] = self._displayed(items[0])
        return items

    def queue_embed(self) -> discord.Embed:
        items = self._displayed_items()
        total = len(items)

        total_secs, duration_partial = queue_runtime(items)

        now, walk = self._queue_eta_seed()

        header = f"Songs: **{total}**"
        if total_secs > 0:
            dur_prefix = "~" if duration_partial else ""
            header += (
                f"\nTotal Duration: **{dur_prefix}{fmt_total_duration(total_secs)}**"
            )

        songs_text = (
            queue_rows(items, first_index=1, now=now, walk=walk)
            or "*The queue is empty.*"
        )

        return discord.Embed(
            title="Queue",
            description=header + "\n\n" + songs_text,
            color=discord.Color.blue(),
        )

    def _resume_left_off_field(self) -> Optional[tuple[str, str]]:
        """(name, value) for the resume notice's "where the last session got to"
        field, or None when nothing recorded it. Call before the front insertion,
        while the queue head is still the restored one. A crash re-queues the
        mid-play song at the head (persisted=False); after a -stop the interrupted
        song is recorded nowhere, and the newest history entry is the last song that
        ran to its END — hence "Last played", not a claim about where playback
        stopped."""
        head = self.queue.peek_next()
        if head is not None and not is_persisted(head) and head.title:
            value = f"**{safe_label(head.title, EMBED_TITLE_LIMIT)}**"
            if head.ts:
                value += f"\n`{fmt_duration(head.ts)}`"
                if head.duration:
                    value += f" / `{fmt_duration(head.duration)}`"
            return "Left off on", value

        last = self.history.latest
        if last is None or not last.title:
            return None
        value = f"**{safe_label(last.title, EMBED_TITLE_LIMIT)}**"
        value += f"\n`{fmt_duration(last.played_secs)}`"
        if last.duration_secs > 0:
            value += f" / `{fmt_duration(last.duration_secs)}`"
        # played_at == 0 means unknown; <t:0:R> would render "56 years ago".
        if last.played_at:
            value += f"\n<t:{int(last.played_at)}:R>"
        return "Last played", value

    def build_resume_notice_embed(
        self, started: QueueObject
    ) -> Optional[discord.Embed]:
        """Heads-up that `-play` on a disconnected bot woke a persisted queue. Build
        before front-inserting, while the queue holds only restored entries; None
        when nothing was restored. `started` is named because this response hosts
        no NP block: the gate is held shut across the enqueue, so current_song is
        still None and the real NP message lands seconds later."""
        items = self.queue.display_items()
        if not items:
            return None

        count = len(items)
        songs = pluralize(count, "song")
        verb = "resume" if count != 1 else "resumes"
        embed = discord.Embed(
            title="❗ Resumed from queue",
            description=(
                # Discord renders markdown here, and a title is yt-dlp's.
                f"Playing now: {safe_label(started.title, EMBED_TITLE_LIMIT)} - "
                f"({started.webpage_url})\n\n"
                f"**{count}** {songs} from the previous session "
                f"{verb} after it."
            ),
            color=discord.Color.orange(),
        )
        # The song being started: the thumbnail sits next to "Playing now".
        if started.thumbnail:
            embed.set_thumbnail(url=started.thumbnail)

        self._add_resume_fields(embed, items)
        return embed

    def build_rejoin_resume_embed(self) -> Optional[discord.Embed]:
        """Heads-up that `-resume` on a disconnected bot rejoined voice and woke a
        persisted queue. Build while the queue head is still the restored one: once
        the gate opens the loop pops it. No song is named: nothing was inserted, so
        the head IS the song the Now Playing card names seconds later. None when the
        restore found nothing."""
        items = self.queue.display_items()
        if not items:
            return None

        count = len(items)
        songs = pluralize(count, "song")
        verb = "resume" if count != 1 else "resumes"
        embed = discord.Embed(
            title="▶️ Resumed from queue",
            description=(
                f"Rejoined voice — **{count}** {songs} from the previous "
                f"session {verb} now."
            ),
            color=discord.Color.green(),
        )
        self._add_resume_fields(embed, items)
        return embed

    def _add_resume_fields(
        self, embed: discord.Embed, items: list[QueueObject]
    ) -> None:
        """The "what the restore found" fields both resume notices carry: where the
        previous session got to, how much queue came back, and how long it runs."""
        left_off = self._resume_left_off_field()
        if left_off is not None:
            embed.add_field(name=left_off[0], value=left_off[1], inline=True)

        count = len(items)
        songs = pluralize(count, "song")
        embed.add_field(name="Queued", value=f"**{count}** {songs}", inline=True)
        total_secs, partial = queue_runtime(items)
        if total_secs > 0:
            prefix = "~" if partial else ""
            embed.add_field(
                name="Runtime",
                value=f"{prefix}{fmt_total_duration(total_secs)}",
                inline=True,
            )

    @property
    def ended_unrecorded(self) -> Optional[YTDL]:
        """The play that has ended but whose history row the loop has not written
        yet — it awaits the prefetch between the two — when the loop will write one:
        not a parked song (its tail records it) and not one that produced no audio.
        The write appends to the cache before it awaits Redis, so the same play can
        briefly be both here and the cache's newest entry."""
        song = self._ended_song
        if song is None or self._skip_history_for is song:
            return None
        if not song.produced_audio:
            return None
        return song

    def claim_current_song_for_history(self) -> Optional[HistoryEntry]:
        """Take the playing song's history entry so a teardown can record it: its
        queue entry was LPOPed at start, clear_connection() drops the parked state
        copy, and the loop is cancelled while parked in play_next.wait().

        SYNCHRONOUS: it reads the song, decides, and takes the _skip_history_for
        marker with no await between, and the loop reads that marker after its
        prefetch await, so exactly one of the two writes. The _ended_song fallback
        covers that await, where current_song is already None. None when there is
        nothing to record."""
        song = self.current_song or self._ended_song
        if song is None:
            return None
        if self._skip_history_for is song:
            # An interjection parked this song's tail, and a teardown leaves the
            # queue intact under its 24h TTL — so -resume plays it and records it.
            return None
        if not song.produced_audio and not (song.is_resume and song.start_offset > 0):
            # ffmpeg exited without a frame: nobody heard it. A resume tail is the
            # exception the loop's `heard_before` also makes: its offset is audio
            # heard under the fragment that parked it.
            return None
        # Captured before cleanup()'s retire_np_host_on_stop() disposes of it: the
        # history row names this message.
        host = self._np_host_message
        entry = HistoryEntry.from_song(
            song,
            guild_id=self._guild.id,
            message_id=host.id if host is not None else 0,
            channel_id=host.channel.id if host is not None else 0,
        )
        self._skip_history_for = song
        return entry

    async def stop(self) -> None:
        await self._cog.cleanup(self._guild)

    # ── State restore ─────────────────────────────────────────────────────────

    def _adopt_cached_settings(self) -> None:
        """Every setting the cache holds, taken before any read. The cache keeps a
        write that did not reach Redis, which seed() never replaces, and it is all a
        player has without a store or a readable snapshot."""
        cached = self._cog.guild_settings.peek(self._guild.id)
        if cached is None:
            return
        if cached.volume is not None:
            self.volume = cached.volume
        self.loudness = cached.loudness_mode()

    async def _restore_state(self) -> None:
        """Restore queue, history, and volume from Redis after a restart. Runs as a
        background task; waits for bot ready so guild members are cached. loop()
        waits on _restore_complete before its first queue_get(): the crash-recovered
        head injected here was never on the Redis list, so an LPOP for it would
        delete an unrelated, still-queued song."""
        self._adopt_cached_settings()
        if self.store is None:
            self._restore_read_failed = True
            self._restore_complete.set()
            return
        settings = self._cog.guild_settings
        try:
            await self.bot.wait_until_ready()
            with _tracer.start_as_current_span(
                "player.state_restore",
                attributes={"discord.guild_id": str(self._guild.id)},
            ) as span:
                try:
                    # Registered from immediately before the read through the SEED
                    # write: a settings write committing after `started` stamps
                    # above it, and seed() leaves that field alone.
                    with settings.reading() as started:
                        # One pipelined read: state hash, pending queue, now-playing
                        # snapshot, newest history.
                        snapshot = await self.store.get_playback_snapshot()
                        if snapshot is None:
                            # Read failed — abort rather than proceed with fabricated
                            # defaults. `finally` still sets _restore_complete.
                            self._restore_read_failed = True
                            log.warning(
                                f"State restore aborted for guild {self._guild.id}: "
                                f"Redis unavailable"
                            )
                            return
                        # The one stamp check, gating the loudness, the volume and
                        # the migration alike. Nothing is awaited from here to the SEED.
                        accepted = settings.seed(
                            self._guild.id, snapshot.config, started=started
                        )
                        if ConfigField.LOUDNESS in accepted:
                            # loudness_mode() degrades an unset or unknown mode.
                            self.loudness = snapshot.config.loudness_mode()
                        # Config, then the legacy :state copy; both are in domain.
                        stored_volume = snapshot.stored_volume
                        if ConfigField.VOLUME in accepted and stored_volume is not None:
                            self.volume = stored_volume
                            if snapshot.config.volume is None:
                                # Seed the legacy value into config, once. The write
                                # path re-checks `started` under the guild's lock: a
                                # volume write or reset can commit while it waits.
                                await settings.write(
                                    self._guild.id,
                                    GuildConfig(volume=stored_volume),
                                    mode=WriteMode.SEED,
                                    since=started,
                                )
                    guild_state = snapshot.state

                    # Display snapshot, so -now works if a song was playing.
                    if snapshot.now_playing is not None:
                        self.play_message = self._build_now_playing_embed_from_data(
                            snapshot.now_playing
                        )

                    # Re-queue the song that was playing at the crash: the parked
                    # entry is written atomically with the LPOP, so one being there
                    # means the bot died between that transaction and the song's end.
                    parked = guild_state.current_song
                    if parked is not None:
                        # The recorded position, straight off the snapshot — no
                        # clock, no IO, so downtime is never credited.
                        position = guild_state.crashed_position_at(time.time())
                        if position is not None:
                            # Cap at duration − 10s so FFmpeg cannot seek past EOF.
                            # Falsy covers both unknown and a livestream's 0: no cap.
                            duration = parked.duration
                            if duration:
                                position = min(position, max(0, duration - 10))
                            log.info(
                                f"Computed recovery position {position}s for "
                                f"'{parked.title}'"
                            )

                        # That entry IS what the start transaction LPOPed; it goes
                        # through the same rehydration path as everything else.
                        crashed_entry = SongQueueEntry.from_crashed_state(
                            guild_state, position=position
                        )
                        if (
                            crashed_entry is not None
                            and await self.queue.restore_crashed(
                                crashed_entry,
                                requester_fallback=self._guild.me or self._guild.owner,
                            )
                        ):
                            log.info(
                                f"Re-queued crashed song "
                                f"'{parked.title}' for guild {self._guild.id}"
                            )
                        # Always clear, re-queued or not: leaving the parked song
                        # set makes every later restart re-enter this block.
                        await self.store.clear_song_end_state()

                    # After the crashed head, so the interrupted song plays first.
                    # restore_entries logs the count itself.
                    count = await self.queue.restore_entries(
                        snapshot.queue,
                        requester_fallback=self._last_author,
                        unreadable=snapshot.queue_unreadable,
                    )

                    # Corrupt entries were already dropped at parse time.
                    self.history.restore(snapshot.history)

                    span.set_attribute("restore.queue_count", count)
                    span.set_attribute(
                        "restore.crashed_song", guild_state.has_crashed_song
                    )

                except Exception as e:
                    # Partial restore: what landed stands, but the queue is no longer
                    # known complete, so an empty one is not "nothing was saved".
                    self._restore_read_failed = True
                    record_span_error(span, e)
                    log.error(
                        f"State restore failed for guild {self._guild.id}: {e}",
                        exc_info=True,
                    )
                    return

                await self.store.refresh_ttl()
        finally:
            # Always signal finished-or-failed so loop() never blocks forever.
            self._restore_complete.set()

    async def repark_crashed_head(self) -> bool:
        """Write a crash-recovered queue head back into the state hash it came from;
        True when something was re-parked. _restore_state clears the parked song as
        soon as it re-queues it, so this player's memory is its only copy.
        Call AFTER cleanup(): its clear_connection() HDELs that same field."""
        head = self.queue.peek_next()
        if self.store is None or head is None or head.unresolved:
            # An unresolved head has no page to park under: its webpage_url is
            # the Spotify track the walk named, or nothing, and the slot would
            # come back as a resolved song pointing at either.
            return False
        if is_persisted(head):
            # Already on the Redis list: parking it would re-queue a second copy.
            return False
        # Backdated by the resume offset as the loop does at vc.play, and seeded as
        # the recorded position, which is what recovery reads back: the blob's own
        # `ts` is overwritten by from_crashed_state.
        await self.store.set_current_song_state(
            SongQueueEntry.from_queue_object(head),
            time.time() - (head.ts or 0),
            start_offset=head.ts or 0,
        )
        return True

    # ── Queue operations ──────────────────────────────────────────────────────

    def enqueue_depth(self) -> int:
        """Songs a new arrival waits behind: everything queued, plus the one playing
        — unless its resume tail is already queued, since that entry is the same
        play. Read once at dispatch, so it is approximate against the insert (±1:
        over while the loop resolves a stream, under when the live song has a
        parked tail from an EARLIER play of the same URL)."""
        depth = self.queue.display_size()
        current = self.current_song
        if current is not None and not self.queue.has_resume_tail(current.webpage_url):
            depth += 1
        return depth

    async def queue_put(
        self,
        obj: Union[QueueObject, Sequence[QueueObject]],
        *,
        prefetch: bool = True,
    ) -> None:
        """Enqueue and, optionally, kick off stream prefetch. prefetch=False for bulk
        playlist enqueues: one batch round-trip, and no per-item tasks — N
        concurrent prefetches mint stream URLs that expire before playback reaches
        them. _prefetch_next_song covers one-ahead prefetch as songs play."""
        items: list[QueueObject] = [obj] if isinstance(obj, QueueObject) else list(obj)
        items = await self.queue.put(items, batch=not prefetch)
        if prefetch and self.store is not None:
            for item in items:
                if not item.unresolved:
                    self._spawn_background(self._warm_stream(item))

    async def _warm_stream(self, item: QueueObject) -> None:
        """One enqueue-time stream warm, under the process-wide background bound.
        One spawns per song, so a paste burst is N of them at once against a four-
        worker pool; the bound is what keeps a worker free for the in-band resolve
        another guild's playback loop is waiting on.

        A normalizing guild's song is then measured here, outside that bound — the
        scan holds no worker — so its turn reads the level instead of waiting on it.
        See docs/ARCHITECTURE.md#when-a-song-is-measured."""
        if self.store is None:
            return
        async with prefetch_warm_slot():
            warmed, stream = await YTDL.warm_stream(item, redis=self.store.redis)
        if warmed is None:
            return
        # The back-fill goes into the queue's slot for the item; a card already
        # rendered from the old object shows it when it next re-renders. A refused
        # swap means the item left the queue: nothing left to measure it for.
        if not self.queue.replace_item(item, warmed):
            return
        normalizing = self.loudness is LoudnessMode.NORMALIZE
        if normalizing and stream is not None and not self.retired:
            await YTDL.prefetch_loudness(warmed, stream, redis=self.store.redis)

    async def queue_put_front(
        self,
        obj: Union[QueueObject, Sequence[QueueObject]],
        *,
        prefetch: bool = True,
    ) -> None:
        """Insert at the front of the queue, then optionally prefetch. Same contract
        as queue_put(); used when -play runs on a disconnected bot with a persisted
        queue, so the requested song plays now and the persisted entries resume
        behind it."""
        items: list[QueueObject] = [obj] if isinstance(obj, QueueObject) else list(obj)
        items = await self.queue.put_front(items)
        if prefetch and self.store is not None:
            for item in items:
                if not item.unresolved:
                    self._spawn_background(self._warm_stream(item))

    async def queue_put_next(
        self,
        obj: Union[QueueObject, Sequence[QueueObject]],
        *,
        prefetch: bool = True,
    ) -> None:
        """Insert so this plays NEXT. The loop's prefetch holds a claim on the head
        for the rest of the current song and nothing may go ahead of a claim (they are
        a prefix, retired by LPOP), so the claim is given back first, as interject()
        does — one killed FFmpeg, a cache-hit re-resolve. It is not re-spawned: the
        slot's claim-then-null protocol with loop() has one slot. `prefetch` warms
        the URL."""
        await self._neutralize_prefetch()
        if self._prefetch_task is not None:
            # loop() read-and-nulled the slot while that cancel settled and started
            # the next song's prefetch, whose claim is open and which put_front lands
            # behind. Once, not a loop: the window is one song boundary wide.
            await self._neutralize_prefetch()
        await self.queue_put_front(obj, prefetch=prefetch)

    async def queue_get(self) -> QueueObject:
        return await self.queue.get()

    async def _cancel_prefetch(self) -> None:
        """Cancel any in-flight prefetch task and wait for it, ahead of -clear's
        drain, so the item it dequeued is back at the front (requeue_front, in its
        CancelledError handler) before the drain. A no-op on a COMPLETED prefetch,
        whose claim clear() retires by resetting the cursor. A prefetch blocked
        inside run_in_executor cannot be interrupted, so this await can sit until
        the worker exits."""
        await cancel_task(self._prefetch_task)

    async def _flush_played(self, items: Sequence[QueueObject]) -> None:
        """Record every item that already played and is now leaving the queue for
        good: interjection resume tails, whose remaining tail -clear/-remove
        discards, so nothing else records them. `played_at > 0.0` is the whole
        test — the loop stamps it at vc.play() and the tail inherits it. -stop and
        the idle disconnect are not covered: they leave the queue intact, so a
        later -resume still plays those tails. Accepted crash window: the mirror
        is destroyed inside the bulk mutex and this runs after it."""
        played = [
            item
            for item in items
            if isinstance(item.played_at, (int, float))
            and not isinstance(item.played_at, bool)
            and item.played_at > 0.0
        ]
        if not played:
            return
        entries = []
        for item in played:
            try:
                entries.append(
                    HistoryEntry.from_queue_object(item, guild_id=self._guild.id)
                )
            except Exception as e:
                # __post_init__ raises rather than coercing, and the mirror is
                # already gone — one malformed wire value must not drop the batch.
                log.warning(
                    f"history flush skipped a malformed entry in guild "
                    f"{self._guild.id}: {type(e).__name__}: {e}"
                )
        if not entries:
            return
        # Concurrently: each write is an independent MULTI plus an outbox push.
        await asyncio.gather(*(self.history.add(entry) for entry in entries))

    async def _dispose_orphaned_cards(self, items: Sequence[QueueObject]) -> None:
        """Retire the frozen NP card of every played tail leaving the queue. A tail
        disposes of its fragment's card when it STARTS, so one destroyed before it
        plays takes the only pointer with it. Fire-and-forget per item: rate-limited
        Discord calls the command must not wait on."""
        for item in items:
            if item.is_resume:
                self._spawn_background(self._dispose_previous_np_card(item))

    async def _retire_failed_dequeue(
        self, item: Optional[QueueObject], *, context: str
    ) -> None:
        """Retire a dequeue that will never play — the third queue exit, owed the
        same pair as -clear and -remove. For a resume TAIL the flush is the only
        writer left: the interrupted fragment declined to record itself. The
        disposal is owed too — the tail holds the ONLY pointer to the card that
        fragment left frozen, and disposal otherwise fires when the tail STARTS."""
        await self.queue.finish_failed_dequeue(item, context=context)
        if item is not None:
            await self._flush_played([item])
            await self._dispose_orphaned_cards([item])

    async def queue_clear(self) -> list[str]:
        await self._cancel_prefetch()  # before the drain — see _cancel_prefetch
        cleared_items = await self.queue.clear()
        # Before the return: a flush failure must surface as a command error
        # rather than a "queue cleared" reply that silently dropped plays.
        await self._flush_played(cleared_items)
        await self._dispose_orphaned_cards(cleared_items)
        return [item_label(item) for item in cleared_items]

    async def queue_shuffle(self) -> str:
        too_few = "There must be at least 4 songs to shuffle the queue"
        # Before the neutralize, which a refused shuffle has no use for.
        if self.queue.display_size() < 4:
            return too_few
        # Neutralize rather than cancel: cancel_task() no-ops on a COMPLETED
        # prefetch, whose claim would pin its song to the front of the reorder.
        await self._neutralize_prefetch()
        try:
            outcome = await self.queue.shuffle()
        finally:
            # The neutralized prefetch took the resolve of the next song with it.
            self._restart_prefetch()
        if outcome is ShuffleOutcome.TOO_FEW_SONGS:
            return too_few
        return "Shuffled!"

    def removal_tier(self, needle: RemoveNeedle) -> Optional[RemoveMode]:
        """The strongest tier this guild reaches: every queued item, claimed ones
        included, the song playing, and the song a completed prefetch holds.
        Synchronous by design — the command scores in-flight requests beside this
        with no await between, so the tier it removes at is one state of the
        world (docs/ARCHITECTURE.md#remove-matching)."""
        playing = self.current_song
        return best_tier(
            (
                self.queue.best_tier(needle),
                needle.tier_of(playing.queued) if playing is not None else None,
                self._prefetched_tier(needle),
            )
        )

    async def queue_remove(
        self, needle: RemoveNeedle, tier: RemoveMode
    ) -> RemoveOutcome:
        """Remove every queued item matching `needle` at `tier` — the tier the
        caller scored over every candidate. The prefetch is settled only when the
        head it claimed matches there: remove() never touches a claimed item, and
        an unrelated removal keeps the prefetched song."""
        outcome = await self._remove_from_queue(
            lambda settle: self.queue.remove(needle, tier, settle=settle),
            wants_head=lambda: self._claimed_head_matches(needle, tier),
        )
        playing = self.current_song
        if playing is not None and needle.tier_of(playing.queued) is tier:
            # Named ahead of a claimed song: it is the one the reply can offer
            # -skip for right now.
            return replace(outcome, blocked="playing")
        return outcome

    async def queue_remove_positions(
        self, positions: Sequence[int], *, through: Optional[int] = None
    ) -> RemoveOutcome:
        """Remove whatever sits at these `-queue` positions when this runs; `through`
        is a position that must exist and stays (GuildQueue.remove_positions). #1
        held by the prefetch is settled first, so the next song is removable.

        Nothing is settled for a removal that cannot happen: settling kills a
        completed prefetch's FFmpeg and re-resolves from scratch, and
        remove_positions removes NOTHING when any position is past the end — so a
        typo beside a real position would have spent a warmed stream for no
        removal at all. The check runs in the mutex hold that remove_positions'
        own does, so the two agree."""

        needed = (*positions, *(() if through is None else (through,)))

        def wants_head() -> bool:
            return (
                1 in positions
                and all(p <= self.queue.display_size() for p in needed)
                and self._prefetch_task is not None
                and self.queue.claimed_head() is not None
            )

        return await self._remove_from_queue(
            lambda settle: self.queue.remove_positions(
                positions, settle=settle, through=through
            ),
            wants_head=wants_head,
        )

    async def _remove_from_queue(
        self,
        remove: Callable[[Callable[[], Awaitable[None]]], Awaitable[RemoveOutcome]],
        *,
        wants_head: Callable[[], bool],
    ) -> RemoveOutcome:
        """Run one queue removal and record what left, settling the prefetch when
        the removal wants the head it holds. `wants_head` is read under the queue's
        mutex, after any wait for it: a prefetch can claim the head during that
        wait. `prefetch_settled` rides the outcome for the command's telemetry."""
        settled = False

        async def settle() -> None:
            nonlocal settled
            if wants_head():
                # Neutralize, not cancel: a completed prefetch keeps its claim on
                # the head. Safe under the mutex: a cancelled prefetch waiting on
                # it gives its claim back (finish_failed_dequeue).
                await self._neutralize_prefetch()
                settled = True

        try:
            outcome = await remove(settle)
            await self._flush_played(outcome.removed)
            await self._dispose_orphaned_cards(outcome.removed)
        finally:
            if settled:
                self._restart_prefetch()
        return replace(outcome, prefetch_settled=settled)

    def _prefetched_tier(self, needle: RemoveNeedle) -> Optional[RemoveMode]:
        """The tier the prefetch's head reaches in the form its neutralize would
        requeue: a completed prefetch's song, or what a running one resolved its
        claim to (the form -queue shows). A lazy search reaches the link it
        resolved to only in that form.

        Gated on the claim, like _claimed_head_matches: `-clear` retires a
        completed prefetch's claim by resetting the cursor and leaves the task
        holding its song, so without this the tier of a song that left the queue a
        command ago would be reported as the removal's own."""
        claimed = self.queue.claimed_head()
        if claimed is None:
            return None
        song = self._prefetched_song()
        if song is not None:
            return needle.tier_of(self._requeued_form(song))
        task, head = self._prefetch_task, self._prefetched_head
        # The head outlives its prefetch, so it counts only for the live claim.
        if task is None or task.done() or head is None or head[0] is not claimed:
            return None
        return needle.tier_of(head[1])

    def _claimed_head_matches(self, needle: RemoveNeedle, tier: RemoveMode) -> bool:
        """Whether this removal takes the song the prefetch holds: the claimed
        item as queued, or the QueueObject its neutralize requeues
        (_prefetched_tier). Both are scored at the removal's own tier."""
        claimed = self.queue.claimed_head()
        if self._prefetch_task is None or claimed is None:
            return False
        return needle.tier_of(claimed) is tier or self._prefetched_tier(needle) is tier

    def _prefetched_song(self) -> Optional[YTDL]:
        """The song a finished prefetch is holding, or None while it is still
        resolving, was cancelled, or raised."""
        task = self._prefetch_task
        if task is None or not task.done() or task.cancelled():
            return None
        return None if task.exception() is not None else task.result()

    def _restart_prefetch(self) -> None:
        """Refill the prefetch slot a bulk mutation emptied, while a song plays.
        Never before vc.play(): a commit refused by a clear() skips the slot read,
        stranding whatever the refill claims. Never on a retired player: an orphan
        prefetch whose resolve failed would LPOP the queue the teardown saved."""
        if not self.retired and self.current_song is not None and self._song_started:
            self.ensure_prefetch()

    # ── Embed building ────────────────────────────────────────────────────────

    def _decorate_for_debug(
        self, embeds: Sequence[discord.Embed], *, span: Optional[trace.Span] = None
    ) -> None:
        """Add the debug footer to what the player sends or edits itself, which
        MusicContext.send never sees. Freshly built embeds only: the cached
        _np_host_own_embeds keep their send-time footer. NP-block callers pass the
        playback span. See docs/ARCHITECTURE.md#debug-footer-seams."""
        self._cog.debug_settings.decorate(embeds, self._guild, span=span)

    def _is_paused_song(self, song: YTDL) -> bool:
        """True only while the voice client holds THIS song paused. The source check
        scopes it to the live card: a finalize edit for the song that just ended can
        land after the next one has started paused, and that card is not paused."""
        vc = self._guild.voice_client
        return (
            isinstance(vc, discord.VoiceClient) and vc.source is song and vc.is_paused()
        )

    def _title_prefix_for(self, song: YTDL) -> str:
        return (
            _PAUSED_TITLE_PREFIX
            if self._is_paused_song(song)
            else _NOW_PLAYING_TITLE_PREFIX
        )

    def _build_now_playing_embed(
        self, song: YTDL, *, position_override: Optional[float] = None
    ) -> discord.Embed:
        """position_override renders the bar at a given position instead of
        song.position_secs (used by _finalize_now_playing() for the complete bar)."""
        lines = []
        position = 0.0
        if song.duration_secs > 0:
            position = (
                position_override
                if position_override is not None
                else song.position_secs
            )
            # Clamped inside progress_line: imprecise metadata plus an FFmpeg -ss
            # offset can push the position past the reported duration.
            bar = progress_line(position, song.duration_secs, label=_clock)
            if bar:
                lines.append(bar)
                lines.append("")
        requester_line = f"Requester: [{requester_mention(song.requester)}]"
        if song.duration_secs > 0:
            # Remaining, not total: a song started mid-stream finishes sooner.
            remaining = max(0, song.duration_secs - int(position))
            requester_line += (
                f"  ·  Estimated finish: {discord_time(time.time(), remaining)}"
            )
        lines.append(requester_line)
        description = "\n".join(lines)
        fields = NowPlayingData.from_song(song)
        return _build_now_playing_base_embed(
            # No markdown: Discord renders embed titles literally.
            title=f"{self._title_prefix_for(song)}{song.title}",
            description=description,
            webpage_url=fields.webpage_url,
            uploader=fields.uploader,
            views=fields.view_count,
            likes=fields.like_count,
            abr=fields.abr,
            asr=fields.asr,
            acodec=fields.acodec,
            thumbnail=fields.thumbnail,
        )

    def _build_paused_embed(self, song: YTDL) -> Optional[discord.Embed]:
        """The paused card, second in the block. None unless the client holds THIS
        song paused, which is what makes it appear on -pause and vanish on -resume:
        every render path rebuilds the block, so nothing has to remove it.

        Slim, because the card above it already carries the title, the frozen bar
        and the thumbnail. position_secs is frozen while paused, so the position is
        the exact point (-ss offset included)."""
        if not self._is_paused_song(song):
            return None
        position = int(song.position_secs)
        if song.duration_secs > 0:
            paused_at = f"{fmt_duration(position)} / {fmt_duration(song.duration_secs)}"
        else:
            paused_at = fmt_duration(position)
        lines = [f"Paused at: `{paused_at}`"]
        ctx = self._pause_context
        if ctx is not None and ctx.song is song:
            # Discord timestamps, not this guild's clock: they render in each
            # viewer's own zone, and the relative one keeps counting on a card no
            # tick will edit again for as long as the song stays paused.
            when = f"<t:{int(ctx.at)}:t>  ·  <t:{int(ctx.at)}:R>"
            lines.append(
                f"Paused by: [{requester_mention(ctx.by)}]  ·  {when}"
                if ctx.by is not None
                else f"Paused since: {when}"
            )
        embed = discord.Embed(
            title=f"{_PAUSED_TITLE_PREFIX}{song.title}",
            description="\n".join(lines),
            color=discord.Color.orange(),
        )
        # Plain text: Discord renders no markdown in a footer, so the command name
        # cannot be code-formatted here.
        embed.set_footer(text="Use -resume to pick this song back up.")
        return embed

    @staticmethod
    def _build_now_playing_embed_from_data(data: NowPlayingData) -> discord.Embed:
        """Reconstruct a now-playing embed from the recovered Redis snapshot.
        Duration goes in the description, in the slot the bar occupies live (no live
        position exists until loop() starts). Rendered as stored."""
        lines = []
        if data.duration:
            lines.append(f"Duration: `{data.duration}`")
            lines.append("")
        lines.append(f"Requester: [{data.requester_mention}]")
        return _build_now_playing_base_embed(
            title=f"{_NOW_PLAYING_TITLE_PREFIX}{data.title}",  # literal, as above
            description="\n".join(lines),
            webpage_url=data.webpage_url,
            uploader=data.uploader,
            views=data.view_count,
            likes=data.like_count,
            abr=data.abr,
            asr=data.asr,
            acodec=data.acodec,
            thumbnail=data.thumbnail,
        )

    def _queue_entry_description(self, item: QueueObject, index: int) -> str:
        """The body both single-entry cards render: one labelled fact per line,
        ending with the ETA position `index` earns."""
        now, walk = self._eta_walk_to(index)
        eta = fmt_eta(now, walk.cumulative_secs, walk.uncertain)
        if item.unresolved:
            if not item.title:
                # A search with no display fields: only its term exists yet.
                search = safe_label(
                    item.search.removeprefix("ytsearch:"), _NEXT_UP_TITLE_MAX
                )
                return f"{search or '?'}\n*resolving...*"
            # An unresolved Spotify track, from the fields it was queued with.
            title = safe_label(item.title, _NEXT_UP_TITLE_MAX)
            linked = (
                f"[**{title}**]({item.webpage_url})"
                if item.webpage_url
                else f"**{title}**"
            )
            artist = safe_label(item.uploader or "", _FIELD_VALUE_MAX) or "Unknown"
            length = (
                fmt_duration(item.duration) if item.duration is not None else "?:??"
            )
            return "\n".join(
                [
                    f"Requested by: [{requester_mention(item.requester)}]",
                    linked,
                    f"Artist: {artist}  ·  Duration: `{length}`",
                    f"Est. playing at {eta}",
                ]
            )
        # Sanitized and capped: a "]" in a masked link's label would close it early,
        # and an uploader is third-party text on the same line as one.
        title = safe_label(item.title, _NEXT_UP_TITLE_MAX) or "Unknown"
        channel = safe_label(item.uploader or "", _FIELD_VALUE_MAX) or "Unknown channel"
        duration = fmt_duration(item.duration) if item.duration is not None else "?:??"
        detail = [f"Channel: {channel}", f"Duration: `{duration}`"]
        if item.is_restart:
            detail.append("🔁 Restarts from `0:00`")
        elif item.is_resume and item.ts:
            detail.append(f"⏮ Resumes at `{fmt_duration(item.ts)}`")
        elif item.ts:
            detail.append(f"Starts at `{fmt_duration(item.ts)}`")
        return "\n".join(
            [
                f"Requested by: [{requester_mention(item.requester)}]",
                f"[**{title}**]({item.webpage_url})",
                "  ·  ".join(detail),
                f"Est. playing at {eta}",
            ]
        )

    def _build_queue_entry_embed(
        self,
        item: QueueObject,
        *,
        index: int,
        title: str,
        note: str = "",
        warning: Optional[str] = None,
    ) -> discord.Embed:
        """One queue entry as a card, shared by the block's "Up next" and the -play
        confirmation so the two cannot drift. `note` follows the ETA line."""
        description = self._queue_entry_description(item, index) + note
        if warning:
            description += f"\n\n{warning}"
        embed = discord.Embed(
            title=title, description=description, color=discord.Color.blue()
        )
        if item.thumbnail:
            embed.set_thumbnail(url=item.thumbnail)
        return embed

    def build_queued_song_embed(
        self, item: QueueObject, *, note: str = "", warning: Optional[str] = None
    ) -> discord.Embed:
        """The -play confirmation. `item` is located by identity, so the ETA is the
        one its real position earns; an entry a concurrent -clear removed renders at
        the tail."""
        index = self.queue.display_index(item) or self.queue.display_size() + 1
        return self._build_queue_entry_embed(
            item,
            index=index,
            title=f"Queued song — #{index}",
            note=note,
            warning=warning,
        )

    def queued_eta(self, item: QueueObject) -> Optional[str]:
        """When `item` is estimated to start, as its queue row renders it. None
        while nothing plays or playback is paused, when no clock is running down,
        and once `item` has left the queue."""
        vc = self._guild.voice_client
        if self.current_song is None or (
            isinstance(vc, discord.VoiceClient) and vc.is_paused()
        ):
            return None
        index = self.queue.display_index(item)
        if index is None:
            return None
        now, walk = self._eta_walk_to(index)
        return fmt_eta(now, walk.cumulative_secs, walk.uncertain)

    def queued_slot(self, tracks: Sequence[QueueObject], *, ahead: int) -> int:
        """The 1-based slot a collection just queued actually took. By IDENTITY —
        a collection may hold the same track twice, and equality would return the
        first one's slot for both. One a concurrent -clear already took is not
        there, and falls back to `ahead`, the depth the insert saw."""
        if not tracks:
            return ahead + 1
        return self.queue.display_index(tracks[0]) or ahead + 1

    def queued_rows(
        self, tracks: Sequence[QueueObject], *, first: int, budget: int = ROWS_BUDGET
    ) -> str:
        """The rows of a collection just queued, as -queue lists them: numbered
        from the slot it took and timed by the walk to it. Read after the insert.
        `budget` is the room the card has left, so the rows and everything around
        them share one bound rather than two."""
        if not tracks:
            return ""
        now, walk = self._eta_walk_to(first)
        return queue_rows(
            tracks,
            first_index=first,
            now=now,
            walk=walk,
            byline=False,
            budget=budget,
        )

    def playlist_facts(
        self, *, ahead: int, runtime: tuple[int, bool], eta: bool = True
    ) -> str:
        """The queued-playlist card's facts, read after the insert like the single-song
        card's: total runtime (queue_runtime's shape), the queued songs that play
        before it, and when its first song starts. A playlist that starts at once
        has no start time to give, and a card whose rows carry their own times
        passes `eta=False`."""
        runtime_secs, partial = runtime
        facts = []
        if runtime_secs > 0:
            prefix = "~" if partial else ""
            facts.append(
                f"Total Duration: **{prefix}{fmt_total_duration(runtime_secs)}**"
            )
        if ahead:
            facts.append(f"Songs ahead: **{ahead}**")
        lines = ["  ·  ".join(facts)] if facts else []
        if not eta:
            return "\n".join(lines)
        now, walk = self._eta_walk_to(ahead + 1)
        if walk.cumulative_secs or walk.uncertain:
            lines.append(
                f"Est. playing at {fmt_eta(now, walk.cumulative_secs, walk.uncertain)}"
            )
        return "\n".join(lines)

    def _build_next_up_embed(self) -> Optional[discord.Embed]:
        item = self.queue.peek_next()
        if item is None:
            return None
        return self._build_queue_entry_embed(
            self._displayed(item), index=1, title="Up next"
        )

    # ── Now-playing host management ───────────────────────────────────────────
    # The NP block lives in exactly one "host" message at a time — always the newest
    # bot message, so the bar is never buried. Command responses adopt it by
    # prepending at send time (MusicContext.send). The previous host is retired:
    # deleted if it was a dedicated NP message, strip-edited otherwise.

    def _build_np_block(
        self,
        song: YTDL,
        *,
        now_playing: Optional[discord.Embed] = None,
        position_override: Optional[float] = None,
        span: Optional[trace.Span] = None,
    ) -> list[discord.Embed]:
        """[now_playing, paused?, next_up?] — the one place encoding the block's
        contents and their order, shared by the attach path and the edit path so a
        card cannot reach one and miss the other.

        The paused card sits directly under the song it describes and is built from
        live client state, so it appears on -pause and is gone on -resume without
        anything deleting it. `now_playing` lets a caller that already built this
        song's embed supply it instead of building an identical one.

        Decorated here, so every render site gets it from one place; decorate
        replaces rather than appends, so a cached play_message decorated more than
        once is safe. `span` follows `song` and is passed by the caller — see
        _push_np_edit."""
        block = [
            now_playing
            if now_playing is not None
            else self._build_now_playing_embed(
                song, position_override=position_override
            )
        ]
        for extra in (self._build_paused_embed(song), self._build_next_up_embed()):
            if extra is not None:
                block.append(extra)
        self._decorate_for_debug(block, span=span)
        return block

    def np_embed_block(
        self, *, now_playing: Optional[discord.Embed] = None
    ) -> list[discord.Embed]:
        """The block for the live song, or [] when none is."""
        song = self.current_song
        if song is None:
            return []
        return self._build_np_block(
            song, now_playing=now_playing, span=self._playback_span
        )

    def _adopt_np_host(
        self,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        *,
        dedicated: bool = False,
    ) -> None:
        """Pointer-first host swap: the pointer update is synchronous, so any tick
        starting after this targets the new host. Retiring the old one is
        fire-and-forget; _retire_np_host's lock orders it after any in-flight tick
        edit against that message."""
        old_msg = self._np_host_message
        old_own = self._np_host_own_embeds
        old_dedicated = self._np_host_dedicated
        if old_msg is not None and message.id < old_msg.id:
            # Overlapping sends complete out of order (channel position is
            # send-START order, adopts run in send-RETURN order). Keep the newer
            # host and shed the older message's block instead.
            self._spawn_background(self._retire_np_host(message, own_embeds, dedicated))
            return
        self._np_host_message = message
        self._np_host_own_embeds = own_embeds
        self._np_host_dedicated = dedicated
        if old_msg is not None and old_msg.id != message.id:
            self._spawn_background(
                self._retire_np_host(old_msg, old_own, old_dedicated)
            )

    def _adopt_np_host_if_current(
        self,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        song: Optional[YTDL],
        *,
        dedicated: bool = False,
    ) -> bool:
        """Adopt gate for every attach site. The block in `message` was built for
        `song` before the send's await; if the song ended or was replaced in flight,
        adopting would install a stale block as host, so the just-sent message sheds
        it instead. True when adopted."""
        if song is not None and self.current_song is song:
            self._adopt_np_host(message, own_embeds, dedicated=dedicated)
            return True
        self._spawn_background(self._retire_np_host(message, own_embeds, dedicated))
        return False

    async def _retire_np_host(
        self,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        dedicated: bool,
    ) -> None:
        """Remove the NP block from a message that is no longer the host. The STRIP
        takes the edit lock so an in-flight tick edit finishes first (a tick landing
        after the strip would resurrect the block). The DELETE does not: nothing can
        resurrect a deleted message, and deletion is a stricter ratelimit bucket."""
        try:
            if dedicated:
                await message.delete()  # pure NP message → remove entirely
            else:
                async with self._np_edit_lock:
                    # response → strip NP block, keep its own embeds
                    await message.edit(embeds=own_embeds)
        except discord.NotFound:
            pass  # user already deleted it — nothing to retire
        except discord.HTTPException as e:
            log.warning(f"NP host retire failed for guild {self._guild.id}: {e}")

    async def _dispose_previous_np_card(self, song: YTDL | QueueObject) -> None:
        """Remove the frozen card the previous fragment of this song left behind.
        Takes either form of the same tail (both carry np_card). With the live
        ref this is _retire_np_host verbatim; after a restart only the ids
        survive and own_embeds cannot be reconstructed, so the by-id delete is
        gated to DEDICATED cards. Never a re-adopt: the live bar belongs at the
        channel bottom. See docs/ARCHITECTURE.md#now-playing-host-invariants."""
        card = song.np_card
        if card is None:
            return
        if card.host_ref is not None:
            await self._retire_np_host(
                card.host_ref.message, card.host_ref.own_embeds, card.dedicated
            )
            return
        mid, cid = card.message_id, card.channel_id
        # Three wire values reach this DESTRUCTIVE call unchecked. dedicated is
        # the authorization, so `is True` and not truthiness (a wire "false" is a
        # truthy string); bool is excluded from the ids because isinstance(True,
        # int) holds and would render "True" into the REST route.
        if card.dedicated is not True or not all(
            isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (mid, cid)
        ):
            return
        # Scoped to THIS guild first: a PartialMessageable validates nothing, so a
        # corrupted channel id would delete a message wherever it resolves.
        if self._guild.get_channel_or_thread(cid) is None:
            return
        # Issues the DELETE without the channel being cached, which it may not be
        # on the restart path.
        channel = self.bot.get_partial_messageable(cid, guild_id=self._guild.id)
        try:
            await channel.get_partial_message(mid).delete()
        except discord.NotFound:
            pass  # channel or message gone — nothing to clean up either way
        except discord.Forbidden:
            pass  # permissions changed since the card was posted
        except discord.HTTPException as e:
            log.warning(f"NP card cleanup failed for guild {self._guild.id}: {e}")
        except Exception as e:
            # discord.py surfaces aiohttp.ClientError and asyncio.TimeoutError once
            # its retries are spent; this runs fire-and-forget.
            log.warning(
                f"NP card cleanup errored for guild {self._guild.id}: "
                f"{type(e).__name__}: {e}"
            )

    def _release_np_host(self) -> None:
        """Clear host state without retiring the message. Used at song end: the
        completed bar stays in the channel as a record."""
        self._np_host_message = None
        self._np_host_own_embeds = []
        self._np_host_dedicated = False
        # Retiring can strip-edit the message outside _push_np_edit, so the cache
        # goes with the host or a stale entry suppresses a needed edit.
        self._np_last_rendered = None
        self._np_last_id = None

    async def retire_np_host_on_stop(self) -> None:
        """-stop / alone-disconnect teardown: dispose of the host so no message keeps
        a live-looking bar for a player that no longer exists. cleanup() calls this
        after the progress/loop tasks are cancelled."""
        host = self._np_host_message
        own = self._np_host_own_embeds
        dedicated = self._np_host_dedicated
        if host is None:
            return
        self._release_np_host()
        await self._retire_np_host(host, own, dedicated)

    async def send_with_np(
        self,
        content: Optional[str] = None,
        *,
        embed: Optional[discord.Embed] = None,
    ) -> discord.Message:
        """Player-initiated sends that bypass ctx.send but must still keep the NP
        block at the bottom — the same splice-send-adopt sequence as
        MusicContext.send."""
        own = [embed] if embed is not None else []
        self._decorate_for_debug(own, span=trace.get_current_span())
        song = self.current_song  # the song the block below is built for
        block = self.np_embed_block()  # decorates its own embeds
        embeds = block + own
        if embeds:
            message = await self._channel.send(content, embeds=embeds)
        else:
            message = await self._channel.send(content)
        if block:
            self._adopt_np_host_if_current(message, own, song)
        return message

    async def update_activity(self, song: Optional[YTDL] = None) -> None:
        if song is not None:
            timestamps: dict[str, int] = {}
            vc = self._guild.voice_client
            is_paused = isinstance(vc, discord.VoiceClient) and vc.is_paused()
            if not is_paused:
                # Backdated by the true audio position, so a -ss/crash-recovered
                # song's tooltip agrees with the bar.
                now_ms = int(time.time() * 1000)
                position_ms = int(song.position_secs * 1000)
                timestamps["start"] = now_ms - position_ms
                if song.duration_secs > 0:
                    timestamps["end"] = timestamps["start"] + song.duration_secs * 1000
            # Paused: no timestamps is the Activity schema's only "frozen"
            # representation.

            # Bot activities reliably render only `name`, so the uploader is packed
            # in as a suffix. `timestamps` still works in the hover tooltip.
            title = song.title or "a song"
            uploader = song.uploader
            raw_name = f"{title} · {uploader}" if uploader else title
            name = raw_name if len(raw_name) <= 128 else raw_name[:127] + "…"

            # `state` renders in both hover and click card for bot activities;
            # details/details_url do not.
            activity = discord.Activity(
                type=discord.ActivityType.listening,
                name=name,
                state=song.duration_label,
                state_url=song.webpage_url,  # discord.py >= 2.6; silent no-op if downgraded
                timestamps=timestamps,
            )
        else:
            # Only reset when no OTHER guild is playing: cleanup() cancels the loop
            # before disconnecting, so this guild's client is still connected here.
            active = any(
                vc.is_playing()
                for vc in self.bot.voice_clients
                if isinstance(vc, discord.VoiceClient) and vc.guild.id != self._guild.id
            )
            if active:
                return
            activity = discord.Game(name="music")
        try:
            await self.bot.change_presence(activity=activity)
        except Exception as e:
            log.warning(f"Failed to update bot activity: {e}", exc_info=True)

    async def pause(
        self,
        vc: discord.VoiceClient,
        *,
        by: Optional[Union[discord.User, discord.Member]] = None,
    ) -> None:
        """Pause playback and sync all pause-tracking state in one place: the Redis
        crash-recovery epoch accounting, the paused card's byline, and the
        progress-bar/Activity refresh. One entry point, so a future call site can't
        forget any of them.

        `by` is the member who asked; the loop parks a returning tail with none, and
        the card omits the byline rather than crediting the pause to whoever
        happened to queue the song."""
        vc.pause()
        song = self.current_song
        # Stamped before the awaits below, so the card cannot render a pause it has
        # no time for. Carries the song so the next one cannot inherit this byline.
        self._pause_context = (
            PauseContext(song=song, at=time.time(), by=by) if song is not None else None
        )
        if self.store is not None:
            # One instant for both writes, so the legacy wall-clock math cannot
            # count the gap between them as playback.
            paused_at = time.time()
            # The exact pause point: the ticking task skips paused songs.
            if self.current_song is not None:
                await self.store.heartbeat(self.current_song.position_secs, paused_at)
            # Still written this release for a rollback; goes one release after.
            await self.store.on_pause(paused_at)
        self.mark_paused()

    async def resume(self, vc: discord.VoiceClient) -> None:
        vc.resume()
        self._pause_context = None
        if self.store is not None:
            await self.store.on_resume(time.time())
        self.mark_resumed()

    def mark_paused(self) -> None:
        self._fire_pause_state_updates()

    def mark_resumed(self) -> None:
        self._fire_pause_state_updates()

    def _fire_pause_state_updates(self) -> None:
        """Debounced refresh of the now-playing embed and the Activity presence:
        nothing rate-limits -pause/-resume, and both targets are rate-limited."""
        if self.current_song is None:
            return
        if (
            self._pause_debounce_task is not None
            and not self._pause_debounce_task.done()
        ):
            self._pause_debounce_task.cancel()
        self._pause_debounce_task = self._spawn_background(
            self._debounced_pause_update()
        )

    async def _debounced_pause_update(self) -> None:
        try:
            await asyncio.sleep(_PAUSE_DEBOUNCE_SECS)
        except asyncio.CancelledError:
            return
        # Gated on the host alone. The block gains and loses a whole card here, so
        # a song too short for a progress task still needs the edit — without it a
        # paused card outlives the pause that built it.
        if self._np_host_message is not None:
            self._spawn_background(self._edit_now_playing_once())
        self._spawn_background(self.update_activity(self.current_song))

    # ── interjection ──────────────────────────────────────────────────────────

    @_tracer.start_as_current_span("player.interject")
    async def interject(
        self,
        qobj: QueueObject,
        vc: discord.VoiceClient,
        *,
        resume_paused: bool = True,
        follow_on: Sequence[QueueObject] = (),
    ) -> Optional[InterjectOutcome]:
        """Play `qobj` immediately; the interrupted song returns afterwards.
        `follow_on` is the rest of a playlist `qobj` heads: it goes between the
        head and the resume entry, so the playlist plays in order and the
        interrupted song comes back after all of it. Capture the current song's
        frame-counted position, front-insert [qobj, *follow_on,
        resume-entry(ts=position)], stop the current song; both entries are
        persisted, so crash recovery mid-interjection works unchanged.

        Interjections STACK: interrupting an interjection parks it in front of the
        tails already waiting, so the queue unwinds LIFO; `ts` is absolute at every
        level. resume_paused decides whether a song interrupted while PAUSED comes
        back paused: True (`--now`) restores it, False (plain -play) brings it back
        playing.

        None when there is no current song, or it ended during prefetch
        neutralization — the caller falls back to a plain front-enqueue. Residual
        race: a song ending naturally while put_front awaits still gets its resume
        entry, replaying its final seconds."""
        current = self.current_song
        # Before the neutralize as well as after it: the neutralize destroys the
        # next song's resolved source, and a song already gone needs neither.
        if current is None or not self.still_live(current):
            return None
        span = trace.get_current_span()
        span.set_attribute("discord.guild_id", str(self._guild.id))
        span.set_attribute("song.interjected_title", qobj.title or "")

        # A completed prefetch bypasses the queue and would play INSTEAD of the
        # front-inserted qobj.
        await self._neutralize_prefetch()

        # Re-check after those awaits (a cancel can block up to yt-dlp's socket
        # timeout): a song no longer live gets no resume tail.
        if not self.still_live(current):
            return None

        was_paused = vc.is_paused()
        position = int(current.position_secs)
        resume: Optional[QueueObject] = None
        # A -restart copy of this song is next, so it already plays again after the
        # interjection; a resume tail ahead of it would play the song a third time.
        restart_pending = is_restart_of(self.queue.peek_next(), current.webpage_url)
        if current.webpage_url and not restart_pending:
            # On the RAW position: the EOF cap below would mask "almost over".
            near_end = (
                current.duration_secs > 0
                and current.duration_secs - position < _MIN_RESUME_REMAINING_SECS
            )
            if current.duration_secs > 0:
                # EOF guard matching the crash-recovery cap.
                position = min(
                    position,
                    max(0, current.duration_secs - _RESUME_EOF_MARGIN_SECS),
                )
            if not near_end:
                # The tail is the same play, so the interrupted song's whole ask
                # comes along: interjected (read at every stack level by the span
                # attribute below), played_at (files the whole play under its first
                # fragment's start), query_source (the tail writes the ONLY row for
                # this play, and the classification is not recoverable from
                # webpage_url) and user_input (what -remove matches on).
                resume = replace(
                    current.queued,
                    webpage_url=current.webpage_url,
                    title=current.title or "",
                    ts=position,
                    duration=current.duration_secs or None,
                    uploader=current.uploader,
                    thumbnail=current.thumbnail,
                    is_resume=True,
                    start_paused=was_paused and resume_paused,
                    # The tail is its own queue entry: it is put_front'd onto the
                    # Redis list, and the card below is set on it afterwards,
                    # so it takes neither a restored head's unlisted state nor the
                    # frozen card of the fragment being interrupted.
                    persisted=True,
                    is_restart=False,
                    np_card=None,
                    # Reset where the rest is inherited: this song is producing
                    # audio, which ends its retry chain.
                    stream_attempts=0,
                    failed_format_ids=frozenset(),
                )

        # The interjection arrives carrying depth 0 from its own command dispatch
        # — it plays immediately by definition — while the tail keeps the
        # interrupted song's analytics, unknown ones included.
        items: list[QueueObject] = [qobj, *follow_on]
        if resume is not None:
            items.append(resume)
            # The song returns, so it is recorded once — when its tail finishes. A
            # song with no resume entry keeps its own entry, matching -skip. One
            # marker suffices at any depth: each interjection stops exactly one
            # song, whose iteration consumes the marker before the next can
            # resolve. Taken BEFORE the put_front await: everything from the
            # guard above to here is synchronous, so nothing can record the play
            # in between.
            self._skip_history_for = current
            # The tail inherits this fragment's NP card, but which message that is
            # is only settled at the fragment's iteration end.
            self._pending_resume_tail = resume
        try:
            # With a tail, the song's park goes in the same MULTI: from here the
            # tail owes its rest. See docs/ARCHITECTURE.md#the-parked-song.
            await self.queue.put_front(items, unpark=resume is not None)
        except BaseException:
            # put_front mutates the deque synchronously and awaits the mirror after,
            # so a cancellation here can leave the tail queued — disarming over one
            # that landed records the song twice. Identity-checked against `resume`.
            if resume is None or not self.queue.holds(resume):
                if self._skip_history_for is current:
                    self._skip_history_for = None
                if self._pending_resume_tail is resume:
                    self._pending_resume_tail = None
            raise

        self.stop_if_live(current, vc)

        # After the insert, so the tail just built is counted.
        span.set_attribute("interject.depth", self.queue.resume_tail_depth())
        # Attribution only: did this cut in front of another interjected song.
        span.set_attribute("interject.over_interjection", current.interjected)
        span.set_attribute("interject.resume_position", position if resume else -1)
        # 1 for a single track, so the attribute is always present and comparable.
        span.set_attribute("interject.playlist_size", len(follow_on) + 1)
        return InterjectOutcome(
            interrupted_title=current.title or "Unknown",
            resume_position=position if resume is not None else None,
            was_paused=was_paused,
            returns_paused=resume is not None and resume.start_paused,
            restart_pending=restart_pending,
        )

    async def settle_prefetch(self) -> None:
        """Take any in-flight prefetch off the board ahead of a front insert that
        must play next (`--now`, `-restart`). Called before a place lock, the cancel of
        a prefetch pinned in the yt-dlp executor runs outside it."""
        await self._neutralize_prefetch()

    async def _neutralize_prefetch(self) -> None:
        """Take the in-flight prefetch off the board so the loop's next dequeue
        comes from the queue head; exactly one of interject()/loop() consumes a
        result (loop()'s read is a synchronous read-and-null). A RUNNING prefetch
        keeps the slot until its cancel settles — nulled first, loop() could take a
        second claim, and two live claims settle by position. Running → cancel (its
        handler requeues the item); completed → rebuild the QueueObject with EVERY
        field, requeue it and kill its FFmpeg; None → it retired its own dequeue."""
        task = self._prefetch_task
        if task is None:
            return
        if not task.done():
            await cancel_task(task)
            if self._prefetch_task is not task:
                # loop() read-and-nulled it while the cancel settled and awaited the
                # same task, so the claim is settled and the result is its consumer's.
                return
        self._prefetch_task = None
        try:
            song = task.result()
        # This reads a *done* task's result, where a cancelled prefetch surfaces as
        # CancelledError and means "no song" — not this coroutine's own
        # cancellation. Listed explicitly because it is not an Exception subclass;
        # the bare tuple form is PEP 758.
        except asyncio.CancelledError, Exception:
            song = None
        if song is None:
            return
        self.queue.requeue_front(self._requeued_form(song))
        # Handed off, not awaited: cleanup() kills the subprocess and blocks on
        # communicate(), and this runs under the caller's place lock. loop() keeps
        # its twin call off its own mutex for the same reason.
        self._spawn_background(asyncio.to_thread(song.cleanup))

    def _requeued_form(self, song: YTDL) -> QueueObject:
        """The QueueObject a built source came from: what a completed prefetch
        goes back on the queue as, and what a stream retry re-mints from."""
        # The ask comes back whole off song.queued — the live retry budget with it,
        # so a dead song cannot loop past the cap — and only what the resolve
        # learned is written over it. Dropping one of these restarts a neutralized
        # resume entry from 0:00 or loses a ?t= offset.
        return replace(
            song.queued,
            webpage_url=song.webpage_url or "",
            title=song.title or "",
            ts=song.start_offset or None,
            duration=song.duration_secs or None,
            uploader=song.uploader,
            thumbnail=song.thumbnail,
        )

    async def _announce_start_offset(self, song: YTDL) -> None:
        """One-line notice for a song starting partway in (a `?t=` link). Sent from
        the loop's start path: at YTDL construction a prefetched song would announce
        itself while the previous one is still playing."""
        try:
            await self._channel.send(
                embed=self._notice(
                    f"Starting song at {fmt_duration(song.start_offset)}",
                    discord.Color.blue(),
                )
            )
        except Exception as e:
            log.warning(
                f"Failed to send start-offset notice in guild {self._guild.id}: {e}"
            )

    def _notice(self, text: str, color: discord.Color) -> discord.Embed:
        """A notice embed carrying debug mode's footer when the guild has it on."""
        embed = notice_embed(text, color)
        self._decorate_for_debug([embed], span=trace.get_current_span())
        return embed

    async def _announce_resume(self, song: YTDL) -> None:
        """One-line notice when an interrupted song returns, sent from the loop's
        start path like _announce_start_offset. Plain channel send, not
        send_with_np: this song's NP host is not sent yet, so send_with_np would
        adopt the notice only for _send_now_playing to retire it."""
        position = fmt_duration(int(song.position_secs))
        if song.start_paused:
            text = (
                f"⏮ Returned to **{song.title}** at `{position}` — still paused. "
                f"Use `-resume` to continue."
            )
        else:
            text = f"⏮ Resuming **{song.title}** at `{position}`"
        try:
            await self._channel.send(embed=self._notice(text, discord.Color.blue()))
        except Exception as e:
            log.warning(f"Failed to send resume notice in guild {self._guild.id}: {e}")

    # ── Playback pipeline helpers ─────────────────────────────────────────────

    async def _resolve_source(self, source: QueueObject) -> QueueObject:
        """The item, with a search resolved to the song it names. Everything the
        ask carries stays on the item — only what yt-dlp learned is written over
        it, and `search` clears, which is what makes it playable."""
        if not source.unresolved:
            return source
        # Full resolve (yt_source's default): an item resolving here is about to
        # play, so the stream URL this extraction yields is wanted immediately.
        resolved = await YTDL.yt_source(
            source.requester,
            source.search,
            redis=self.store.redis if self.store is not None else None,
            query_source=source.query_source,
            queued_at=source.queued_at,
            queue_position=source.queue_position,
            source_id=source.source_id,
            collection_id=source.collection_id,
            user_input=source.user_input,
            # What the ask knows about the recording: the walk's ISRC and its
            # length, which pick the album master over the music video.
            isrc=source.isrc,
            expected_duration=source.duration,
        )
        # The term and the recording clear together: both steered this resolve,
        # and a resolved entry writes neither.
        return replace(
            source,
            webpage_url=resolved.webpage_url,
            title=resolved.title,
            duration=resolved.duration,
            uploader=resolved.uploader,
            thumbnail=resolved.thumbnail,
            search="",
            isrc=None,
            # The term and recording it cleared, kept for a re-ask should the
            # video it resolved to fail its age check at stream time.
            resolved_from=resolved.resolved_from,
        )

    def _channel_bitrate(self) -> Optional[int]:
        """The connected voice channel's bitrate ceiling in bits/s, or None while
        this guild is not connected. Only a lossless source spends it; every other
        serve is capped by what it already threw away."""
        vc = self._guild.voice_client
        if not isinstance(vc, discord.VoiceClient):
            return None
        return vc.channel.bitrate

    async def _stream_source(
        self, source: QueueObject, *, allow_reextract: bool = True
    ) -> Optional[YTDL]:
        self._last_stream_error = None
        try:
            return await YTDL.yt_stream(
                source,
                self._channel,
                volume=self.volume,
                loudness=self.loudness,
                channel_bitrate=self._channel_bitrate(),
                redis=self.store.redis if self.store is not None else None,
                allow_reextract=allow_reextract,
            )
        except Exception as e:
            ctx = trace.get_current_span().get_span_context()
            trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else "unavailable"
            # yt-dlp's raw text carries its bug-report boilerplate and its
            # --cookies-from-browser advice, neither of which means anything here.
            self._last_stream_error = StreamFailure(
                detail=(
                    e.user_message
                    if isinstance(e, ExtractionError)
                    else f"{type(e).__name__}: {e}"
                ),
                trace_id=trace_id,
            )
            log.error(
                f"Error processing song: {type(e).__name__}: {e} [trace_id={trace_id}]",
                exc_info=True,
            )
            return None

    def still_live(self, song: YTDL) -> bool:
        """Is `song` still the song the loop is playing? Each term is a window a
        command can wake up in: play_next is set before current_song is cleared,
        a -skip, --now or -restart may already have stopped it, and a finished loop
        task is a torn-down player. See docs/ARCHITECTURE.md#-restart."""
        return (
            self.current_song is song
            and not self.play_next.is_set()
            and not self._stopped_deliberately
            and not (self._player is not None and self._player.done())
        )

    def stop_if_live(self, song: YTDL, vc: discord.VoiceClient) -> bool:
        """Stop `song` only while it is still live: the front-inserted entries play
        next either way, and stopping a song the loop moved past kills the NEXT one.
        Records the stop, which the loop clears at its next vc.play()."""
        if not self.still_live(song):
            return False
        self.note_deliberate_stop()
        vc.stop()
        return True

    async def unpark_live(self, song: YTDL) -> None:
        """Delete the park while `song` is still live, ahead of a command stopping
        it: a restart re-queues whatever is parked, and the loop deletes the park
        only after the song's `after` runs. Bounded by _UNPARK_TIMEOUT_SECS. See
        docs/ARCHITECTURE.md#the-parked-song."""
        if self.store is None or not self.still_live(song):
            return
        try:
            async with asyncio.timeout(_UNPARK_TIMEOUT_SECS):
                # One attempt: a re-send landing after the next song's start
                # transaction would delete that song's park.
                with send_once():
                    await self.store.clear_song_end_state()
        except TimeoutError:
            log.warning(
                f"unpark before a stop took over {_UNPARK_TIMEOUT_SECS}s in guild "
                f"{self._guild.id}; the loop deletes the park when the song ends"
            )

    async def stop_live(self, song: YTDL, vc: discord.VoiceClient) -> bool:
        """The stop a command issues: unpark_live, then stop_if_live."""
        await self.unpark_live(song)
        return self.stop_if_live(song, vc)

    def holds_prefetch(self, task: asyncio.Task[Optional[YTDL]]) -> bool:
        """Whether `task` is the one in the prefetch slot, the task loop() settles."""
        return self._prefetch_task is task

    @property
    def torn_down(self) -> bool:
        """Retired, or the playback loop has exited."""
        return self._retired or (self._player is not None and self._player.done())

    @property
    def stopped_deliberately(self) -> bool:
        """Whether a command stopped the live song, as opposed to it ending."""
        return self._stopped_deliberately

    def hand_over_to_restart(self, song: YTDL) -> Optional[trace.SpanContext]:
        """After -restart stops `song`: retire its NP card, and have the restart's trace
        link back to this play's. Returns that play's span context, or None when it had
        no trace."""
        self._retire_np_for = song
        if self._playback_span is None:
            return None
        self._restart_of = self._playback_span.get_span_context()
        return self._restart_of

    @staticmethod
    def _blacklist_after(song: YTDL, attempts_used: int) -> frozenset[str]:
        """The formats the next attempt should deprioritize.

        The FIRST retry blacklists nothing: attempt 2 retries in place with a fresh
        URL, and only attempt 3 goes sideways. Demoting sooner promotes AAC 140,
        which costs a lossy generation and ~18x the ffmpeg CPU.
        """
        if attempts_used < 2:
            return song.failed_format_ids
        format_id = song.data.get("format_id")
        return song.failed_format_ids | ({str(format_id)} if format_id else frozenset())

    async def _retry_failed_stream(self, song: YTDL) -> None:
        """Re-queue a song whose stream never opened, so it plays again from the next
        rung of its audio ladder.

        The loop neutralized the prefetch when it decided to retry, and
        queue_put_next gives back any claim a command opened since, so the retry
        lands ahead of the song that was going to play next. The cache entry is
        dropped first so the retry resolves fresh, and the failed format rides the
        entry so the fresh walk tries the others first.
        """
        # A crash-recovered head stays persisted=False through the rebuild, so its
        # retry exists only in this process — a restart drops it, notice and all.
        attempts_used = song.stream_attempts + 1
        log.warning(
            f"stream produced no audio for {song.webpage_url} "
            f"(format {song.data.get('format_id')}) — retrying, attempt "
            f"{attempts_used + 1} of {_STREAM_PLAY_ATTEMPTS}"
        )
        if self.store is not None and song.webpage_url:
            await invalidate_stream_cache(self.store.redis, song.webpage_url)
        # played_at means "audio started", and none did, so the retry carries no
        # stamp and the loop stamps it when a stream opens. A resume tail is the
        # exception: its offset IS audio someone heard.
        heard_before = song.is_resume and song.start_offset > 0
        retry = replace(
            self._requeued_form(song),
            played_at=song.played_at if heard_before else 0.0,
            stream_attempts=attempts_used,
            failed_format_ids=self._blacklist_after(song, attempts_used),
            # NOT carried: nothing resets this flag once the user resumes, so a
            # retried tail would park itself paused again on every attempt.
            start_paused=False,
            # Dropped: the pointer is a one-shot, and this song already started and
            # disposed of its predecessor's card. Carrying it re-announces "Resuming…"
            # on every further attempt.
            np_card=None,
        )
        # prefetch=False: the entry was just invalidated, and the loop resolves
        # this song in-band on its next iteration.
        await self.queue_put_next(retry, prefetch=False)
        embed = self._notice(
            f"YouTube refused the audio stream for **{song.title}** — retrying "
            f"(attempt {attempts_used + 1}/{_STREAM_PLAY_ATTEMPTS})…",
            discord.Color.orange(),
        )
        try:
            await self._channel.send(embed=embed)
        except Exception as e:
            log.warning(
                f"Failed to send stream-retry notice in guild {self._guild.id}: {e}"
            )

    def note_deliberate_stop(self) -> None:
        """Record that the live song is about to be stopped by us, not by ffmpeg.
        Call BEFORE vc.stop(); the loop clears it at each vc.play(). A stop we
        initiate reaches `after` as error=None — indistinguishable, on frame count
        alone, from a dead stream — and still_live() refuses a song stopped here."""
        self._stopped_deliberately = True

    async def _drop_unplayable_stream_cache(self, song: YTDL) -> None:
        """Drop the cached stream URL of a song that ended with no frame, no error,
        and no deliberate stop. A BACKSTOP: discord.py reports a failing ffmpeg
        through `after` (the `stream_failed` path _handle_dead_stream owns); what
        reaches here is the window where `_check_process_returncode` sees poll()
        still None. Cache only: being wrong costs one re-extraction, while widening
        `stream_failed` on the same evidence would suppress a real history entry.
        A zero-frame song reaching the loop's iteration end IS still recorded, while
        claim_current_song_for_history refuses one — do not "align" them without
        deciding which record the archive is supposed to hold."""
        if self.store is None or not song.webpage_url:
            return
        dropped = await invalidate_stream_cache(self.store.redis, song.webpage_url)
        # Report the outcome, not the intent: the common case has nothing cached.
        if dropped:
            log.warning(
                "stream ended with no audio and no error, dropped its cached URL: "
                f"{song.webpage_url}"
            )
        else:
            log.info(
                "stream ended with no audio and no error; nothing was cached for "
                f"{song.webpage_url}"
            )

    async def _handle_dead_stream(self, song: YTDL) -> None:
        """Report a song whose stream never opened and whose retries are spent.
        Drop the cached URL, else the next -play replays the dead one, and say so
        in the channel: a failure ffmpeg swallows is invisible to the listener."""
        log.error(
            f"stream produced no audio, treating as failed playback: {song.webpage_url}"
        )
        if self.store is not None and song.webpage_url:
            await invalidate_stream_cache(self.store.redis, song.webpage_url)
        attempts = song.stream_attempts + 1
        embed = self._notice(
            f"Could not play **{song.title}** — YouTube refused the audio stream "
            f"on {attempts} attempt{'s' if attempts != 1 else ''}. "
            "Queue it again to retry.",
            discord.Color.red(),
        )
        try:
            await self._channel.send(embed=embed)
        except Exception as e:
            log.warning(
                f"Failed to send playback-failure notice in guild {self._guild.id}: {e}"
            )

    async def _send_np_host_message(
        self, *, now_playing: Optional[discord.Embed] = None
    ) -> Optional[discord.Message]:
        """Send a dedicated NP host message (its embeds are only the block) and
        adopt it. None when there is no live song, or the song changed while the
        send was in flight (the stale message is deleted instead of adopted)."""
        song = self.current_song
        block = self.np_embed_block(now_playing=now_playing)
        if not block:
            return None
        message = await self._channel.send(embeds=block)
        if not self._adopt_np_host_if_current(message, [], song, dedicated=True):
            return None
        return message

    @property
    def home_channel(self) -> discord.TextChannel:
        """The text channel this player posts in — where the Now Playing host
        lives. Decides whether a reply may carry the live block or has to be a
        static copy; cog_before_invoke re-points it."""
        return self._channel

    def now_playing_snapshot(self, song: YTDL) -> discord.Embed:
        """A static Now Playing card for `song`, its bar frozen where the song is —
        what `-now` answers with outside home_channel, since a copy sent elsewhere
        cannot be updated."""
        return self._build_now_playing_embed(song)

    async def repin_now_playing(self) -> bool:
        """-now: re-host the NP block at the bottom as a fresh dedicated message.
        The updater follows the host pointer and picks up the new message next
        tick. False when no song is live."""
        return await self._send_np_host_message() is not None

    async def rehost_np_after_resume(self) -> None:
        """-resume: when a command response hosts the block, re-host onto a fresh
        dedicated message so the resumed bar sits at the bottom of the channel
        rather than under whatever that response said. A dedicated host is left
        alone — it carries nothing but the block, which the resume edit rebuilds
        in place."""
        if self._np_host_message is None or self._np_host_dedicated:
            return
        await self._send_np_host_message()

    async def _send_now_playing(self, song: YTDL) -> None:
        # Release before the send, so a partial send never leaves the host pointing
        # at the previous song's message, which a later mark_paused()/mark_resumed()
        # would overwrite.
        self._release_np_host()
        try:
            self.play_message = self._build_now_playing_embed(song)
            message = await self._send_np_host_message(now_playing=self.play_message)
            if message is None:
                return
            if song.duration_secs >= 5:
                self._progress_task = asyncio.create_task(self._progress_updater(song))
        except Exception as e:
            log.error(f"embed error: {e}")

    async def _push_np_edit(
        self,
        song: YTDL,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        *,
        position_override: Optional[float] = None,
        span: Optional[trace.Span] = None,
    ) -> bool:
        """Rebuild the host's embeds — a fresh NP block, then its cached own embeds
        — and push one edit. Shared by the tick, the debounced pause/resume refresh
        and the song-end finalize. False when the message no longer exists.
        `span` follows `song` and is passed by the caller: the finalize awaits
        _np_edit_lock, and by then _playback_span may name the next song."""
        try:
            block = self._build_np_block(
                song, position_override=position_override, span=span
            )
            embeds = block + own_embeds
            # Discord's per-message cap: drop the own-embeds tail, never the block.
            embeds = embeds[:10]
            # Skip the PATCH when the payload is identical to the last one pushed
            # to this host. See docs/ARCHITECTURE.md#now-playing-host-model
            rendered = [e.to_dict() for e in embeds]
            if rendered == self._np_last_rendered and message.id == self._np_last_id:
                return True
            await message.edit(embeds=embeds)
            # Recorded only after a successful edit: caching a payload we failed
            # to push would suppress the retry that fixes it.
            self._np_last_rendered = rendered
            self._np_last_id = message.id
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException as e:
            log.warning(f"Now-playing edit failed for guild {self._guild.id}: {e}")
            return True

    async def _edit_now_playing_once(self) -> None:
        """One embed edit outside the periodic tick, for the debounced pause/resume
        refresh. Holds the edit lock and re-reads the host inside it: an edit
        landing after a retire's strip would resurrect the block."""
        song = self.current_song
        if song is None:
            return
        async with self._np_edit_lock:
            host = self._np_host_message
            if host is None:
                return
            if not await self._push_np_edit(
                song, host, self._np_host_own_embeds, span=self._playback_span
            ):
                # Adopt is lock-free, so a command response may have swapped in a
                # new host during this PATCH — releasing would orphan its block.
                if self._np_host_message is host:
                    self._release_np_host()

    async def _finalize_now_playing(
        self,
        song: YTDL,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        *,
        completed: bool = True,
        span: Optional[trace.Span] = None,
    ) -> None:
        """One last embed edit once a song has stopped, so the bar lands on its true
        final state rather than wherever the last tick fell. completed=False renders
        where it actually stopped: a 100% bar for a skipped song would be a false
        record. Every argument is captured by the CALLER: all may point at the next
        song by the time this fire-and-forget task runs. The lock orders this write
        after a debounce-spawned edit still in flight."""
        if song.duration_secs <= 0:
            return  # no bar was ever shown for this song — nothing to finalize
        async with self._np_edit_lock:
            await self._push_np_edit(
                song,
                message,
                own_embeds,
                # None → the live position_secs, frozen at the stop point.
                position_override=song.duration_secs if completed else None,
                span=span,
            )

    def _spawn_background(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Fire-and-forget task tracked in _background_tasks."""
        return spawn_background(coro, self._background_tasks)

    def _fire_finalize_now_playing(
        self,
        song: YTDL,
        message: discord.Message,
        own_embeds: list[discord.Embed],
        *,
        completed: bool = True,
    ) -> None:
        # _playback_span read here, synchronously: the task this spawns can wake
        # after the next song has claimed the slot.
        self._spawn_background(
            self._finalize_now_playing(
                song,
                message,
                own_embeds,
                completed=completed,
                span=self._playback_span,
            )
        )

    async def _progress_updater(self, song: YTDL) -> None:
        while True:
            # Read per tick: a change lands after the tick in progress.
            interval = self._cog.guild_settings.np_refresh_secs(self._guild.id)
            await asyncio.sleep(interval)
            vc = self._guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or vc.source is not song:
                return  # song changed under us; loop() owns cancellation
            if vc.is_paused():
                continue  # frozen — mark_resumed() fires a debounced edit
            async with self._np_edit_lock:
                # Re-read inside the lock: a host swap during the sleep must not
                # leave the edit targeting the about-to-be-stripped message.
                host = self._np_host_message
                if host is None:
                    continue  # dormant: no visible NP until re-hosted
                if not await self._push_np_edit(
                    song, host, self._np_host_own_embeds, span=self._playback_span
                ):
                    # Host deleted by a user — go dormant; the next command
                    # response (or -now) re-hosts. Adopt is lock-free, so only
                    # release OUR host.
                    if self._np_host_message is host:
                        self._release_np_host()

    async def _heartbeat_updater(self, song: YTDL) -> None:
        """Record the playback position to Redis on a fixed cadence. Separate from
        _progress_updater, which is display-gated: a song with no visible bar must
        still be recoverable. Also re-arms the guild keys' TTL once per
        _TTL_REARM_SECS of playback, so a song outliving GUILD_TTL keeps its queue."""
        rearm_at = time.monotonic() + _TTL_REARM_SECS
        while True:
            await asyncio.sleep(config.heartbeat_interval_secs())
            vc = self._guild.voice_client
            if not isinstance(vc, discord.VoiceClient) or vc.source is not song:
                return  # song changed under us; loop() owns cancellation
            if vc.is_paused():
                # Frames are frozen and pause() already recorded the exact point.
                continue
            if self.store is not None:
                try:
                    await self.store.heartbeat(song.position_secs, time.time())
                    if time.monotonic() >= rearm_at:
                        await self.store.refresh_ttl()
                        rearm_at = time.monotonic() + _TTL_REARM_SECS
                except Exception as e:
                    # @_guild_op already swallows Redis failures, so this is a
                    # defect that would recur every tick; cancel_task never awaits
                    # a task that ended on its own, so log it here.
                    log.error(
                        f"playback heartbeat stopped: {type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    return

    async def _cancel_heartbeat_task(self) -> None:
        await cancel_task(self._heartbeat_task)
        self._heartbeat_task = None

    async def _cancel_progress_task(self) -> None:
        """Await before the next song's _send_now_playing(), so no concurrent edit
        for the old song races the new message send."""
        await cancel_task(self._progress_task)
        self._progress_task = None

    async def _cancel_pause_debounce(self) -> None:
        await cancel_task(self._pause_debounce_task)
        self._pause_debounce_task = None

    def ensure_prefetch(self) -> asyncio.Task[Optional[YTDL]]:
        """The one-ahead prefetch, started only into an EMPTY slot. Every slot write
        goes through here: a task started over a live one strands that one's claim
        and drifts _cursor for good, since loop() settles only the task it reads."""
        if self._prefetch_task is None:
            self._prefetch_task = asyncio.create_task(self._prefetch_next_song())
        return self._prefetch_task

    @_tracer.start_as_current_span("player.prefetch")
    async def _prefetch_next_song(self) -> Optional[YTDL]:
        """Pre-resolve and stream the next queued song while the current one plays.
        Accounts for its own dequeue on every non-success path: cancellation gives
        the claim back with the item, failure settles it on both legs. On success
        the claim stays open and loop()'s commit settles it."""
        if self.queue.empty():
            return None
        try:
            source = self.queue.get_nowait()
        except asyncio.QueueEmpty:
            return None
        trace.get_current_span().set_attribute("discord.guild_id", str(self._guild.id))
        claimed = source
        try:
            source = await self._resolve_source(source)
            if source is not claimed:
                self._prefetched_head = (claimed, source)
            # No re-extraction here: -clear, -shuffle and -remove await this task's
            # cancel, and an executor job cannot be interrupted. The play-time
            # resolve decides.
            song = await self._stream_source(source, allow_reextract=False)
        except asyncio.CancelledError:
            held = self.queue.claimed_head()
            if source is claimed and held is not None:
                # A warm swapped the slot for a back-filled copy while this ran,
                # and the slot's object is the one to give back. Only an
                # unresolved item resolves here and only a resolved one is
                # warmed, so a resolve to hand back rules the swap out.
                source = held
            self.queue.requeue_front(source)
            raise
        except Exception as e:
            record_span_error(trace.get_current_span(), e)
            log.error(f"Prefetch error: {type(e).__name__}: {e}", exc_info=True)
            await self._retire_failed_dequeue(source, context="prefetch failure")
            return None
        if song is None:
            # _stream_source swallowed a failure — retire the dequeue as the raise
            # path does, or the deque and the mirror sit one entry ahead forever.
            await self._retire_failed_dequeue(source, context="prefetch failure")
            return None
        return song

    # ── Main playback loop ────────────────────────────────────────────────────

    async def loop(self) -> None:
        await self.bot.wait_until_ready()
        # Before the first dequeue: an LPOP for the crash-recovered head, which was
        # never on the Redis list, would delete a still-queued song.
        await self._restore_complete.wait()
        # Wait for a voice connection. The timeout is not optional: a player parked
        # here is not in queue_get(), so the idle disconnect below cannot fire, and
        # a player that never connects would leak its mps entry and task forever.
        while True:
            try:
                async with async_timeout.timeout(_PLAYBACK_GATE_TIMEOUT):
                    await self._playback_gate.wait()
                break
            except asyncio.TimeoutError:
                if self._playback_holds or self._playback_gate.is_set():
                    # A hold means a command is mid-join and owns the teardown
                    # decision. The gate check is needed too: this handler runs a
                    # tick after the timer fires, so a release can land in between
                    # and leave holds 0 with the gate already open.
                    continue
                log.info(
                    f"Playback gate timed out for guild {self._guild.id} "
                    f"(never connected to voice), tearing down player"
                )
                asyncio.create_task(self.stop())
                return
        prefetched_song: Optional[YTDL] = None

        while not self.bot.is_closed():
            self.play_next.clear()
            self._song_started = False
            # True while this iteration holds a claim the commit has not settled, so
            # the outer handler can settle it. Cleared at the commit, not at song
            # end — the release it guards deletes an item.
            claim_outstanding = False
            # Whether that claim has an entry on the Redis list. Carried rather than
            # re-derived from `source`, which the prefetched branch leaves None.
            claim_persisted = True
            # Each iteration spans a full song and roots its own trace, so one song
            # is one trace. See docs/ARCHITECTURE.md#observability.
            with _tracer.start_as_current_span(
                "player.loop.iteration",
                context=Context(),
                attributes={"discord.guild_id": str(self._guild.id)},
            ) as span:
                try:
                    prefetch_used = prefetched_song is not None
                    span.set_attribute("prefetch.used", prefetch_used)
                    # Captured where each path takes its item and handed to the
                    # commit below: a clear() in between voids this dequeue even if
                    # a put() has since refilled the display.
                    commit_generation = self.queue.generation
                    if prefetched_song is not None:
                        self.current_song = prefetched_song
                        prefetched_song = None
                        claim_outstanding = True  # the prefetch's get_nowait() is ours
                        # Read off the song: a prefetch CAN claim a persisted=False
                        # item (a cold-start -play front-inserts AHEAD of the
                        # crash-recovered head). Popping for one that was never on
                        # the list deletes the next real entry.
                        claim_persisted = self.current_song.persisted
                        # `source` stays None because a YTDL is not a QueueObject.
                        should_pop_queue = claim_persisted
                        source = None
                    else:
                        source = None
                        idle_secs = self._cog.guild_settings.idle_timeout_secs(
                            self._guild.id
                        )
                        try:
                            async with async_timeout.timeout(idle_secs) as idle:
                                source = await self.queue_get()
                                claim_outstanding = True
                                # Safe before the resolve: `persisted` is not
                                # one of the display fields the resolve's copy
                                # writes over, so it reads the same either side.
                                claim_persisted = is_persisted(source)
                                # Re-read: a clear() during the blocking get
                                # belongs to the queue this item came from.
                                commit_generation = self.queue.generation
                                idle.reschedule(
                                    asyncio.get_running_loop().time()
                                    + _IN_BAND_RESOLVE_TIMEOUT_SECS
                                )
                                source = await self._resolve_source(source)
                        except asyncio.TimeoutError:
                            log.warning("Queue timed out, disconnecting")
                            asyncio.create_task(self.stop())
                            return
                        except Exception:
                            # _resolve_source() raised after queue_get() already
                            # dequeued `source` — balance that dequeue, then
                            # re-raise into the outer handler.
                            if source is not None:
                                await self._retire_failed_dequeue(
                                    source, context="resolve failure"
                                )
                                claim_outstanding = False
                            raise
                        self.current_song = await self._stream_source(source)
                        should_pop_queue = is_persisted(source)

                    if self.current_song is None:
                        await self._retire_failed_dequeue(
                            source, context="failed-song pop"
                        )
                        claim_outstanding = False
                        failure = self._last_stream_error
                        if failure is not None:
                            message = (
                                "Failed to load the next song, skipping.\n"
                                f"**Reason:** `{failure.detail}`\n"
                                f"**Trace ID:** `{failure.trace_id}`"
                            )
                        else:
                            message = "Failed to load the next song, skipping."
                        try:
                            await self.send_with_np(
                                embed=notice_embed(message, discord.Color.red())
                            )
                        except Exception as e:
                            log.warning(
                                f"Failed to send skip-notification in guild {self._guild.id}: {e}"
                            )
                        continue

                    span.set_attribute("song.title", self.current_song.title or "")
                    _link_stream_provenance(span, self.current_song)
                    if self.current_song.is_restart:
                        span.set_attribute("song.is_restart", True)
                        if self._restart_of is not None:
                            span.add_link(self._restart_of, {"link.kind": "restart_of"})
                            self._restart_of = None
                    # Advances with the song, not the iteration: a failed resolve
                    # renders no card, so the previous song's tail keeps naming its
                    # own trace.
                    self._playback_span = span

                    # The commit and the start transaction under ONE mutex hold —
                    # see GuildQueue.commit_dequeue. The store dispatch is the only
                    # await in here and _START_WRITE_TIMEOUT bounds it; vc.play()
                    # and vc.pause() are synchronous and never precede the commit.
                    vc: discord.VoiceClient
                    song: YTDL
                    discarded: Optional[YTDL] = None
                    landed = False
                    async with self.queue.commit_dequeue(commit_generation) as ok:
                        if not ok:
                            # Cleared while this song resolved: the clear() reset
                            # the cursor, so the claim is already settled. The
                            # FFmpeg reap waits until the hold is released —
                            # cleanup() blocks on the subprocess.
                            claim_outstanding = False
                            discarded, self.current_song = self.current_song, None
                        else:
                            try:
                                # The gate opens only once channel.connect() has
                                # completed the handshake, so an assert suffices.
                                voice = self._guild.voice_client
                                assert isinstance(voice, discord.VoiceClient)
                                assert self.current_song is not None
                                vc = voice
                                # Local binding: pyright's narrowing doesn't survive
                                # the awaits below, and every write in this
                                # iteration stays on the same song.
                                song = self.current_song

                                # The commit settled the claim. Cleared here, not at
                                # song end: left standing across the song it would
                                # release whatever sits at the head by then — the
                                # next song once the prefetch below claims it.
                                claim_outstanding = False

                                # Written from the player thread, read after
                                # play_next.wait(); call_soon_threadsafe orders the
                                # write before the wait returns.
                                play_error: list[Optional[Exception]] = [None]

                                def _after_play(
                                    error: Optional[Exception],
                                    _title: str = song.title or "",
                                ) -> None:
                                    # discord.py hands ffmpeg's failure here and
                                    # nowhere else. A deliberate vc.stop() arrives
                                    # as error=None.
                                    if error is not None:
                                        play_error[0] = error
                                        log.error(
                                            f"playback error for {_title}: {error}"
                                        )
                                    self.bot.loop.call_soon_threadsafe(
                                        self.play_next.set
                                    )

                                self._stopped_deliberately = False
                                vc.play(song, after=_after_play)
                                self._song_started = True
                                if song.start_paused:
                                    # Park the player thread SYNCHRONOUSLY, before
                                    # any await, so a song returning paused leaks
                                    # a frame or two. Idempotent with the full
                                    # pause() below, which runs after the start
                                    # transaction so its pause_start_epoch survives
                                    # that transaction's HDEL.
                                    vc.pause()
                                play_start = (
                                    time.time()
                                )  # capture immediately before any awaits
                                # Stamped once and inherited by every later fragment.
                                # Before the state write, or the parked entry
                                # persists 0.0 and a crash recovers no start.
                                song.played_at = song.played_at or play_start

                                # One MULTI/EXEC: every state field, the display
                                # snapshot, and the list leg. Clean and persisted →
                                # LPOP. Stale mirror → the list is REPLACED from
                                # memory, since an LPOP would retire the wrong
                                # entry. A crash-recovered head was never on the
                                # list, so only state is written.
                                if self.store is not None:
                                    # The -ss offset twice: backdated into the epoch
                                    # the legacy fallback extrapolates from, and
                                    # passed as the seed the heartbeat has not
                                    # written yet.
                                    backdated_start = play_start - song.start_offset
                                    current = SongQueueEntry.from_song(song)
                                    now_playing = NowPlayingData.from_song(song)
                                    try:
                                        async with asyncio.timeout(
                                            _START_WRITE_TIMEOUT
                                        ):
                                            if self.queue.mirror_dirty:
                                                landed = await self.store.rebuild_queue_and_start_song(
                                                    current,
                                                    self.queue.mirror_entries(),
                                                    backdated_start,
                                                    now_playing=now_playing,
                                                    start_offset=song.start_offset,
                                                )
                                            elif should_pop_queue:
                                                landed = await self.store.pop_queue_and_start_song(
                                                    current,
                                                    backdated_start,
                                                    now_playing=now_playing,
                                                    start_offset=song.start_offset,
                                                )
                                            else:
                                                landed = await self.store.set_current_song_state(
                                                    current,
                                                    backdated_start,
                                                    now_playing=now_playing,
                                                    start_offset=song.start_offset,
                                                )
                                    except TimeoutError:
                                        log.error(
                                            f"start transaction timed out after "
                                            f"{_START_WRITE_TIMEOUT}s in guild "
                                            f"{self._guild.id}; playing without persisting"
                                        )
                                    # In this block because the store is the
                                    # ticker's only writer. After the seed above,
                                    # so the first tick cannot race it; create_task
                                    # is synchronous, so it does not extend the hold.
                                    self._heartbeat_task = asyncio.create_task(
                                        self._heartbeat_updater(song)
                                    )
                            finally:
                                # A raise between the settle and the write —
                                # vc.play() refusing a dropped voice client — is
                                # recorded like a write that did not land.
                                if self.store is not None:
                                    self.queue.note_mirror_write(
                                        landed=landed, retired=should_pop_queue
                                    )

                    if discarded is not None:
                        discarded.cleanup()
                        continue

                    if self.store is not None and not landed:
                        # Memory dropped the entry; the list still holds it. The
                        # next start replaces the list instead of LPOPing it; a
                        # crash before then replays this song from the stale entry.
                        log.error(
                            f"start transaction did not land in guild "
                            f"{self._guild.id}; the queue mirror is stale until the "
                            "next song start rebuilds it"
                        )

                    if song.start_paused:
                        # The player thread was already paused at vc.play; the full
                        # pause() engages the Redis pause epochs and the debounced
                        # embed/Activity refresh.
                        await self.pause(vc)
                    if song.is_resume:
                        await self._announce_resume(song)
                    elif song.start_offset > 0:
                        await self._announce_start_offset(song)

                    await self.update_activity(song)
                    await self._send_now_playing(song)
                    # Strictly after the new card is up, so the bar is never absent
                    # from the channel. _send_now_playing releases the host before
                    # sending and swallows failures, so a 403 leaves no card and
                    # disposing would delete the only bar in the channel.
                    if song.is_resume and self._np_host_message is not None:
                        self._spawn_background(self._dispose_previous_np_card(song))

                    # A -restart or -shuffle may already have filled the slot.
                    self.ensure_prefetch()

                    await self.play_next.wait()

                    # Zero frames AND an ffmpeg error means the stream never opened.
                    # Zero frames alone also describes a song parked paused by an
                    # interjection or stopped the instant it started; an error alone
                    # also describes a mid-song death that earns its history entry.
                    # A THIRD case — zero frames, no error, no deliberate stop — is
                    # handled below by _drop_unplayable_stream_cache.
                    stream_failed = (
                        not song.produced_audio and play_error[0] is not None
                    )
                    span.set_attribute("song.stream_failed", stream_failed)

                    # Decided HERE, not beside the requeue at the iteration tail:
                    # by the tail _prefetch_task is claimed into a local, so the
                    # neutralize below would no-op and the already-resolved next
                    # song would play INSTEAD of the retry. stream_attempts counts
                    # plays spent before this one.
                    retrying = (
                        stream_failed
                        and song.stream_attempts + 1 < _STREAM_PLAY_ATTEMPTS
                        and self._consecutive_dead_songs < _STREAM_FAILURE_CIRCUIT
                    )
                    span.set_attribute("song.stream_retrying", retrying)

                    # Must fully retire before the next iteration's
                    # _send_now_playing(), or an in-flight edit for this song could
                    # race the new message being sent. Before the neutralize below
                    # too, which can sit for the yt-dlp socket timeout while the
                    # updater keeps advancing a dead song's bar.
                    await self._cancel_progress_task()
                    await self._cancel_pause_debounce()
                    if retrying:
                        await self._neutralize_prefetch()

                    # Capture the host, release it (the finished bar stays behind as
                    # a record), then fire one last edit so the bar shows its true
                    # final state. A -restart plays this song again, so its bar is
                    # retired instead; identity, cleared either way.
                    retire_np = self._retire_np_for is song
                    self._retire_np_for = None
                    if retire_np:
                        span.set_attribute("song.ended_by", "restart")
                    finished_host = self._np_host_message
                    finished_own = self._np_host_own_embeds
                    finished_dedicated = self._np_host_dedicated
                    self._release_np_host()
                    # The id that lands in play_history.message_id, on the span
                    # because 0 is ambiguous in the stored row.
                    span.set_attribute(
                        "song.np_host_id",
                        str(finished_host.id) if finished_host is not None else "",
                    )
                    if finished_host is not None:
                        if stream_failed or retire_np:
                            # No 100% bar above a failure notice, and an
                            # interrupted song's bar belongs to its restart's card:
                            # dispose of the block rather than finalize it.
                            self._spawn_background(
                                self._retire_np_host(
                                    finished_host, finished_own, finished_dedicated
                                )
                            )
                        elif self.current_song is not None:
                            # A skipped, interjected or dead song finalizes at its
                            # true position, never 100%. The edit fires either way:
                            # the tick would leave the bar frozen a tick before the
                            # interruption.
                            self._fire_finalize_now_playing(
                                self.current_song,
                                finished_host,
                                finished_own,
                                completed=_reached_end(self.current_song),
                            )

                    # Stop advertising this song as current before the prefetch
                    # await below, the first point another coroutine can interleave:
                    # MusicContext.send's attach gate is `current_song is not None`,
                    # and left set, a command response would prepend a block for an
                    # ended song and adopt ITSELF as host, which the next
                    # _send_now_playing() releases without retiring. `song` is this
                    # iteration's copy, and what the history entry is built from.
                    self.current_song = None
                    self.play_message = None  # -now must not serve a finished song
                    # The play is no longer current but its row is not written yet,
                    # and a teardown can land during the prefetch await.
                    self._ended_song = song
                    # Below current_song = None: this task always exists, so awaiting
                    # it yields, and the block above must stay synchronous.
                    await self._cancel_heartbeat_task()
                    # Before the prefetch await, the first that can outlast a
                    # deploy: a restart re-queues whatever is parked. See
                    # docs/ARCHITECTURE.md#the-parked-song.
                    if self.store is not None:
                        await self.store.clear_song_end_state()

                    # Claim-then-await: interject() may have neutralized (and nulled)
                    # the task while this iteration sat in play_next.wait(). Both
                    # sides read-and-null synchronously, so exactly one consumer
                    # sees any given result.
                    prefetch_task = self._prefetch_task
                    self._prefetch_task = None
                    prefetched_song = None
                    if prefetch_task is not None:
                        try:
                            prefetched_song = await prefetch_task
                        except asyncio.CancelledError:
                            prefetched_song = None

                    # interject() stopped this song with a resume entry pending —
                    # history records it when the tail ends. Identity match, and
                    # the marker clears either way: one left for a song that ended
                    # during interject()'s awaits must not eat this song's entry.
                    skip_history = self._skip_history_for is song
                    self._skip_history_for = None
                    # Same identity, same clear-either-way rule: hand the tail the
                    # card this fragment is leaving frozen. Late-bound because THIS
                    # is where the host settles — an id taken at interjection time
                    # can name a message the confirmation's own adopt already
                    # retired. Not mirrored to Redis here, but any later
                    # rebuild_queue re-serializes this object, so the live ids do
                    # reach the wire — which is why _dispose_previous_np_card
                    # guards them as hostile input.
                    pending_tail = self._pending_resume_tail
                    self._pending_resume_tail = None
                    # A -playnow that landed in this song's death window parked a
                    # tail, and that tail IS the re-queue — retrying as well queues
                    # the song twice. The tail is stamped with the spent budget
                    # instead, since interject() built it with a fresh one.
                    folded_into_tail = (
                        retrying
                        and pending_tail is not None
                        and pending_tail.webpage_url == song.webpage_url
                    )
                    stamps: dict[str, Any] = {}
                    if folded_into_tail and pending_tail is not None:
                        attempts_used = song.stream_attempts + 1
                        stamps["stream_attempts"] = attempts_used
                        stamps["failed_format_ids"] = self._blacklist_after(
                            song, attempts_used
                        )
                    if skip_history and pending_tail is not None:
                        stamps["np_card"] = (
                            NpCard(
                                message_id=finished_host.id,
                                channel_id=finished_host.channel.id,
                                dedicated=finished_dedicated,
                                host_ref=NpHostRef(
                                    message=finished_host, own_embeds=finished_own
                                ),
                            )
                            if finished_host is not None
                            else None
                        )
                    if stamps and pending_tail is not None:
                        # interject() put the tail on the deque, so the queue swaps
                        # its slot for the stamped copy, which the next rebuild writes.
                        # A refused swap is a -clear/-remove inside the prefetch
                        # await above: the tail is gone and the stamps go with it.
                        if not self.queue.replace_item(
                            pending_tail, replace(pending_tail, **stamps)
                        ):
                            span.set_attribute("song.tail_stamps_lost", True)
                    # stream_failed means THIS fragment never opened a stream —
                    # "nobody heard it" for a fresh song, but not for a resume tail,
                    # whose offset is audio heard under the fragment that parked it
                    # and declined to record. A retried fragment never records; the
                    # terminal attempt records exactly once, so a stream-failed
                    # resume tail cannot write twice. Exhaustion falls through
                    # unchanged, so a tail's final failure still records.
                    heard_before = song.is_resume and song.start_offset > 0
                    if (
                        not skip_history
                        and not retrying
                        and (not stream_failed or heard_before)
                    ):
                        await self.history.add(
                            HistoryEntry.from_song(
                                song,
                                guild_id=self._guild.id,
                                # The host captured at song end: _np_host_message was
                                # nulled above, and a retired dedicated host is already
                                # deleted. Both ids come off that message; 0 = nothing
                                # hosted it.
                                message_id=(
                                    finished_host.id if finished_host is not None else 0
                                ),
                                channel_id=(
                                    finished_host.channel.id
                                    if finished_host is not None
                                    else 0
                                ),
                            )
                        )

                    # Written, or declined — either way a teardown from here has
                    # nothing left to claim. One exception: until the retry's put
                    # lands, a retried resume tail exists only as this local, so it
                    # stays claimable or a -stop there loses the audio silently.
                    if not (retrying and heard_before and not folded_into_tail):
                        self._ended_song = None

                    await self.update_activity(None)

                    # Last: current_song is already cleared, so the notice goes out
                    # alone rather than re-hosting an NP block for a song that never
                    # played. The retry's put lands here too, after the iteration's
                    # own bookkeeping, so the requeue never races it.
                    if stream_failed:
                        if folded_into_tail:
                            # The tail IS the re-queue: back on the queue carrying
                            # the budget stamped above, or off it by the mutation
                            # that refused the stamp.
                            pass
                        elif retrying:
                            await self._retry_failed_stream(song)
                            # Now a queue object, so _flush_played covers it and a
                            # teardown must not claim it a second time.
                            self._ended_song = None
                        else:
                            self._consecutive_dead_songs += 1
                            await self._handle_dead_stream(song)
                    elif song.produced_audio:
                        # Audio played, so the next failure gets a full budget.
                        self._consecutive_dead_songs = 0
                    elif (
                        not song.produced_audio
                        and not self._stopped_deliberately
                        and not song.start_paused
                    ):
                        # Zero frames, no error, nobody stopped it. start_paused is
                        # the one other ending that looks identical and says
                        # nothing about the URL.
                        await self._drop_unplayable_stream_cache(song)
                except asyncio.CancelledError:
                    span.set_attribute("loop.cancelled", True)
                    await self._cancel_progress_task()
                    await self._cancel_heartbeat_task()
                    await self._cancel_pause_debounce()
                    await self.update_activity(None)
                    raise
                except Exception as e:
                    record_span_error(span, e)
                    log.error(
                        f"Unhandled error in playback loop: {type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    # A claim reaches here only from the window between the dequeue
                    # and the commit. finish_failed_dequeue, not release: release
                    # drops the item from memory alone, leaving its mirror entry for
                    # the next LPOP to retire in its place. persisted= travels
                    # because `source` is None for a prefetched claim.
                    if claim_outstanding:
                        await self.queue.finish_failed_dequeue(
                            source,
                            context="unhandled loop error",
                            persisted=claim_persisted,
                        )
                    # Awaited: the prefetch returns its item through requeue_front,
                    # and claims settle by POSITION, so letting that land after this
                    # handler's own settle swaps the two songs.
                    await cancel_task(self._prefetch_task)
                    self._prefetch_task = None
                    await self._cancel_progress_task()
                    await self._cancel_heartbeat_task()
                    await self._cancel_pause_debounce()
                    # No finalize for a song that errored — just release the host.
                    self._release_np_host()
                    prefetched_song = None
                    self._skip_history_for = None
                    # A tail left holding this slot would receive a LATER fragment's
                    # card ids and delete the wrong message.
                    self._pending_resume_tail = None
                    self._retire_np_for = None
                    self._ended_song = None
                    self.current_song = None
                    self.play_message = None
                    if self.store is not None:
                        await self.store.clear_song_end_state()
                    try:
                        # Inside the try: a raise here escapes both handlers and
                        # kills the playback task. Hand-built rather than send_embed
                        # so the debug footer lands before the send.
                        error_embed = discord.Embed(
                            title="Playback error — skipping song",
                            description=f"**{type(e).__name__}:** {e}",
                            color=discord.Color.red(),
                        )
                        error_embed.set_footer(text=trace_footer(span))
                        self._decorate_for_debug([error_embed], span=span)
                        await self._channel.send(embed=error_embed)
                    except Exception as e:
                        log.warning(
                            f"Failed to send playback-error embed in guild {self._guild.id}: {e}"
                        )
