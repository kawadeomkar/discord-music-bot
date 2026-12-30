import asyncio
import contextlib
import copy
import functools
import math
import os
import re
import signal
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from enum import Enum
from typing import Any, Final, Optional, TypedDict, Union, cast
from urllib.parse import parse_qs, quote_plus, urlparse

import aiohttp
import discord
import yt_dlp as youtube_dl
from yarl import URL
from yt_dlp.utils import UnsupportedError, YoutubeDLError

import redis.asyncio as aioredis
from opentelemetry import trace
from opentelemetry.trace import StatusCode

from src import config, hostguard
from src.guild_state import LoudnessMode
from src.queue_item import NpCard, QueueObject, SearchAsk
from src.redis_client import cache_del, cache_get, cache_set
from src.sources import YTSource, is_link, is_mix, parse_input, played_id_of
from src.telemetry import get_tracer
from src.util import (
    LoopSemaphore,
    PoolSlotUnavailable,
    ProgressFn,
    cancel_task,
    current_traceparent,
    fmt_duration,
    get_logger,
    spawn_background,
    start_single_flight,
)
from src import ytdlp_pool as ytdlp_pool_module
from src.ytdlp_pool import YtdlpPool

log = get_logger(__name__)
_tracer = get_tracer(__name__)


def build_extraction_pool() -> YtdlpPool:
    """The extraction pool, its workers guarded against private addresses
    (src/hostguard.py). A function so a test can read the wiring: the instance
    below is replaced in every test.
    The sink is a lambda because _publish_progress is defined below: a direct
    reference here is a NameError at import, in every spawned worker too."""
    return YtdlpPool(
        progress_sink=lambda message: _publish_progress(message), guard_hosts=True
    )


# The process's one extraction pool; its lifecycle lives on the object. Tests
# patch this name to swap in a thread-pool-backed instance.
ytdlp_pool = build_extraction_pool()


# One extraction's live progress, by inflight key: _extract_once single-flights on
# the URL, so the second caller of a playlist issues no request of its own and
# would otherwise watch a card that never moves while the first one's fills.
_PROGRESS_SUBSCRIBERS: dict[str, list[ProgressFn]] = {}

# Entries per message. The bar has ten visible cells, so at 1,671 tracks a cell is
# 167 entries and nothing on screen can tell 25 from 1 — while the queue's _wlock
# is shared across workers and one write per entry is 1,671 of them per playlist.
_PROGRESS_EVERY = 25


def _publish_progress(message: Any) -> None:
    """Hand one worker message to every card watching that extraction.

    Runs on YtdlpPool's drain THREAD, so it must not block and must not touch the
    event loop: every subscriber is an integer store the loop only ever reads.
    """
    try:
        request_id, done, total = message
        if not isinstance(request_id, str):
            raise TypeError(f"request id is {type(request_id).__name__}")
    except TypeError, ValueError:
        log.warning(f"malformed progress message: {message!r}")
        return
    # Copied: a subscriber may unsubscribe from the event loop between iterations
    # of this loop, which runs on the drain thread.
    for report in list(_PROGRESS_SUBSCRIBERS.get(request_id, ())):
        try:
            report(done, total)
        except Exception as e:
            log.warning(f"progress subscriber failed: {e!r}")


@contextlib.contextmanager
def _progress_subscription(request_id: str, report: ProgressFn) -> Iterator[None]:
    """Watch `request_id` for as long as this resolve runs. A message from a
    superseded extraction of the same playlist can still land here; counts are
    absolute and readers take max(), so the worst it does is run the bar slightly
    ahead of the walk that is actually running. That is also what a break-heal
    retry looks like: the second attempt restarts at 0 and the bar holds where
    the first one left it rather than going backwards."""
    subscribers = _PROGRESS_SUBSCRIBERS.setdefault(request_id, [])
    subscribers.append(report)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):
            subscribers.remove(report)
        if not subscribers:
            _PROGRESS_SUBSCRIBERS.pop(request_id, None)


# The queue a put last failed on. A wedged queue fails every later put of the walk,
# and it is one per executor generation, so this is one WARNING per generation.
_PUT_FAILED_ON: Optional[Any] = None


def _count_entry(request_id: str, info: dict[str, Any], *, incomplete: bool) -> None:
    """yt-dlp match_filter, bound to one extraction with functools.partial.

    MUST return None on every path. _match_entry tests `if reason is not None`
    (YoutubeDL.py:1664), so any other value — "" and 0 included — silently drops
    the entry, and a non-None return on the PLAYLIST-level call at :2088 drops the
    whole playlist. Hence one unconditional return and no conditional paths.
    See docs/ARCHITECTURE.md#progress-out-of-a-yt-dlp-worker.
    """
    global _PUT_FAILED_ON
    queue: Optional[Any] = None
    try:
        index = info.get("playlist_index")
        queue = ytdlp_pool_module.worker_progress_queue()
        if queue is None:
            return None
        if index is None:
            # YoutubeDL.py:2088, once, before any entry: the playlist infodict,
            # which carries the header count _tab.py:793 read off page 1. It is
            # the only way that number reaches the parent before the walk ends.
            queue.put_nowait((request_id, 0, info.get("playlist_count")))
        elif index % _PROGRESS_EVERY == 0:
            # :2161 only, the site carrying an index — and the index IS the
            # progress value. Reached only for an entry check_filter() (:1587)
            # resolves through its `ie_key` and whose `url` that extractor's
            # is_single_video accepts: a flat-entry shape change upstream stops
            # every per-entry call, silently, with the playlist still queued.
            queue.put_nowait((request_id, index, None))
    except Exception as e:
        # yt-dlp does not wrap match_filter, so a queue.Full or a closed queue
        # would escape extract_info as a RemoteCallError and tell the user the
        # playlist could not be fetched, by a progress bug. Logged because the
        # opposite failure is silent: YoutubeDL.py:1625-1628 catches a TypeError
        # from this callback and substitutes None for backward compatibility.
        # log, not _YTDLP_LOGGER: that channel is yt-dlp's own warnings, the
        # early-warning system for YouTube rule changes, and this is ours.
        if queue is None or queue is not _PUT_FAILED_ON:
            _PUT_FAILED_ON = queue
            log.warning(f"progress queue put failed: {e!r}")
    return None


class ExtractionError(Exception):
    """A yt-dlp failure flattened to cross the process boundary (yt-dlp's own
    errors carry a live traceback and will not pickle). Every field must have a
    default: BaseException.__reduce__ rebuilds as `cls(*args)`, and a required
    positional raises while UNPICKLING in the parent, bricking the pool."""

    def __init__(
        self,
        message: str = "",
        original_type: str = "",
        expected: bool = False,
        video_id: str = "",
        cause_type: str = "",
        unsupported: bool = False,
        age_restricted: bool = False,
        blocked_host: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.original_type = original_type
        self.expected = expected
        self.video_id = video_id
        self.cause_type = cause_type
        # UnsupportedError, classified in the worker where the original type still
        # exists; yt_source reads it to say "not a site I can play".
        self.unsupported = unsupported
        # The video (video_id) asks a signed-out client to confirm its age. A search
        # that landed on one can still be answered by music search.
        self.age_restricted = age_restricted
        # The worker's host guard refused a connection: the link, or a redirect
        # behind it, leads to an address off the public internet.
        self.blocked_host = blocked_host

    @property
    def user_message(self) -> str:
        """The only yt-dlp text safe to show a user. expected=True is yt-dlp's own
        user-facing reason ("Private video"), minus its "ERROR: " prefix;
        expected=False can carry bug-report boilerplate, so it degrades to a
        generic line. The full message still reaches the span and logs."""
        if self.blocked_host:
            return hostguard.REFUSAL
        if not self.expected:
            return "Couldn't load this track — the extractor hit an unexpected error."
        prefix = "ERROR: "
        message = self.message
        if message.startswith(prefix):
            message = message[len(prefix) :]
        return message or "Couldn't load this track."


def _classify_ytdlp_error(e: BaseException) -> ExtractionError:
    """Mine the classification that exists only here, inside the worker."""
    # extract_info wraps the extractor's error in a DownloadError; a direct call
    # into an extractor (_music_search) raises it bare.
    inner: Optional[BaseException] = e
    exc_info = getattr(e, "exc_info", None)
    if isinstance(exc_info, tuple) and len(exc_info) == 3 and exc_info[1] is not None:
        inner = exc_info[1]
    cause = getattr(inner, "cause", None) or getattr(e, "cause", None)
    # extract_info wraps an UnsupportedError in a DownloadError carrying the
    # original in exc_info, so check both.
    unsupported = isinstance(e, UnsupportedError) or isinstance(inner, UnsupportedError)
    message = str(e)
    return ExtractionError(
        message=message,
        original_type=type(e).__name__,
        expected=bool(getattr(inner, "expected", False)),
        video_id=str(getattr(inner, "video_id", "") or ""),
        cause_type=type(cause).__name__ if cause is not None else "",
        unsupported=unsupported,
        age_restricted=bool(_AGE_GATE_RE.search(message)),
        blocked_host=hostguard.refused_by_guard(e),
    )


# The reasons yt-dlp's own `_is_agegated` matches in a playability status, as they
# reach the raised message. The player request asks for English (hl=en), so the
# wording does not follow the host's locale.
_AGE_GATE_RE = re.compile(r"confirm your age|age-restricted", re.IGNORECASE)


class _YTDLVideoInfoRequired(TypedDict):
    """The two fields read by direct subscript; yt-dlp always populates both
    once `data` is narrowed to a single video."""

    url: str
    webpage_url: str


class AudioCandidate(TypedDict, total=False):
    """One rung of a song's audio ladder, mined in the worker before `formats` is
    dropped. Field-for-field the shape a candidate promotes onto the info-dict it came
    from (_CANDIDATE_FIELDS), so a fallback URL that wins the probe is indistinguishable
    downstream from one yt-dlp selected itself.
    """

    url: str
    format_id: str
    acodec: str
    abr: float
    asr: int
    protocol: str
    vcodec: str
    audio_channels: int


class YTDLVideoMetadata(TypedDict, total=False):
    """The descriptive half of an info-dict, what _enrich_queueobject() and
    _record_serving_format() read."""

    title: str
    uploader: str
    uploader_url: str
    upload_date: str
    thumbnail: str
    description: str
    # float, not int: yt-dlp's SoundCloud extractor emits 942.762-style values.
    # Every read wraps this in int().
    duration: float
    tags: list[str]
    view_count: int
    like_count: int
    dislike_count: int
    abr: float
    asr: int
    acodec: str
    # Container extension. Read beside acodec by _encode_bitrate_kbps, because a
    # direct WAV or AIFF arrives with acodec=None: yt-dlp infers acodec from the
    # extension only for aac/opus/mp3/flac/vorbis.
    ext: str
    # Channel count of the served format. _passthrough_codec refuses more than
    # two: `-c:a copy` also copies OpusHead, and clients decode only the front pair.
    audio_channels: int
    # Format shape, mirrored in _STREAM_CACHE_FIELDS: how _record_serving_format
    # tells an audio-only serve from a degraded muxed/HLS one.
    format_id: str
    protocol: str
    vcodec: str
    # Not yt-dlp's: the loudness YouTube's own player normalizes this song against,
    # lifted from the player response in the worker (_lift_player_loudness).
    loudness_lkfs: float
    # yt-dlp's live flags. A livestream is never scanned; a direct file reports
    # neither, nor a duration (_scan_target).
    is_live: bool
    live_status: str
    # Not yt-dlp's: the served track's itag 249, which a loudness scan reads in
    # place of the 251 that plays (_lift_scan_url, _scan_target).
    scan_url: str
    # The song's audio ladder, best first, candidate[0] being the format above.
    # Mined in the worker (_mine_audio_candidates) and walked at probe time, so a
    # revoked URL costs one sideways probe instead of the song.
    audio_candidates: list[AudioCandidate]


class YTDLVideoInfo(YTDLVideoMetadata, _YTDLVideoInfoRequired, total=False):
    """A single video's fields once yt_source() has unwrapped "entries". Only
    url/webpage_url are guaranteed. Mirrors _STREAM_CACHE_FIELDS field-for-field
    plus `traceparent`."""

    # Stamped by _cache_stream, never by yt-dlp: the trace of the extraction that
    # minted this URL. Absent on a fresh extraction.
    traceparent: str
    # Not from yt-dlp: stamped by _cache_stream when the URL probed PLAYABLE, so a
    # play seconds later can skip re-probing what was just confirmed. Absent on a
    # fresh info-dict and on entries written before the stamp existed.
    probed_at: float


class YTDLEntry(YTDLVideoMetadata, total=False):
    """One leaf of yt-dlp's info-dict tree: a search result's full video, or a
    flat playlist's sparser id/title/url shape. Not recursive — yt_source skips
    nested playlists (`_type == "playlist"`)."""

    url: str
    webpage_url: str
    id: str
    _type: str
    ie_key: str
    # Flat-entry fields: `channel` is a lockupViewModel result's `uploader`, and
    # `live_status` is the only warning that a live entry's `duration` is None.
    channel: str
    live_status: str
    # Music-search fields, read from InnerTube by _music_search_entries: the
    # artist segment as shown, the row's kind ("song", "video", "episode"), its
    # musicVideoType minus the prefix ("ATV", "OMV", "UGC"), and whether it is the
    # top-result card.
    artists: str
    music_kind: str
    music_video_type: str
    music_top: bool


class YTDLExtractResult(YTDLEntry, total=False):
    """What _ytdlp_extract returns before narrowing: a YTDLEntry that MAY carry
    `entries`, so it cannot promise `url`. Call sites cast() once the shape is
    known."""

    entries: list[Optional[YTDLEntry]]


# Collections no caller reads once process=True has hoisted the served format's
# fields to the top level; commonly 100 KB-1 MB pickled worker->parent, so
# dropped in the worker. _STREAM_CACHE_FIELDS is what callers do consume. The
# fallback audio ladder is mined out of `formats` first (see _slim_info).
_UNUSED_INFO_COLLECTIONS = frozenset(
    {
        "formats",
        "requested_formats",
        "requested_downloads",
        "thumbnails",
        "automatic_captions",
        "subtitles",
        "heatmap",
        "chapters",
    }
)


# Bound at import so slimming survives tests patching `youtube_dl.YoutubeDL`.
_sanitize_info = youtube_dl.YoutubeDL.sanitize_info

# Audio URLs one extraction keeps, INCLUDING the format yt-dlp selected — so three
# keeps the selection plus its two best alternatives. Only the alternatives are
# stored; the selection is already at the top level (see _candidate_ladder).
_STREAM_CANDIDATES = 3

# The per-format fields a candidate carries, and exactly the shape a winner promotes
# onto the info-dict — one tuple for both directions, so everything downstream
# describes the URL actually being played.
_CANDIDATE_FIELDS = (
    "url",
    "format_id",
    "acodec",
    "abr",
    "asr",
    "protocol",
    "vcodec",
    "audio_channels",
)


def _candidate_shape(fmt: dict[str, Any]) -> AudioCandidate:
    """Slim one format down to the candidate fields it actually carries. Absent keys
    stay absent rather than becoming None, so a promoted candidate never contradicts
    YTDLVideoInfo's non-optional types."""
    return cast(
        AudioCandidate, {k: fmt[k] for k in _CANDIDATE_FIELDS if fmt.get(k) is not None}
    )


def _mine_audio_candidates(node: dict[str, Any]) -> list[AudioCandidate]:
    """The audio URLs worth trying for one video, best first — mined in the worker
    because _slim_info drops `formats` and these URLs exist nowhere else afterwards.

    yt-dlp sorts `formats` worst→best, so the walk is reversed. `-drc` variants and
    foreign-language dubs are skipped so a fallback never changes what the song sounds
    like. See docs/ARCHITECTURE.md#stream-retry-ladder.
    """
    formats = node.get("formats")
    if not isinstance(formats, list) or not node.get("url"):
        # No format list (extract_flat entries) or no selected stream: nothing to mine.
        return []
    if node.get("vcodec") not in (None, "none"):
        # A muxed selection already means the audio-only path is degraded, so it gets
        # no alternatives — only the rung 0 _candidate_ladder synthesizes.
        return []
    language = node.get("language")
    ladder: list[AudioCandidate] = []
    for fmt in reversed(formats):
        if not isinstance(fmt, dict) or not fmt.get("url"):
            continue
        if fmt.get("vcodec") not in (None, "none"):
            continue
        if fmt.get("acodec") in (None, "none"):
            continue
        if str(fmt.get("format_id") or "").endswith("-drc"):
            continue
        if language is not None and fmt.get("language") not in (None, language):
            continue
        ladder.append(_candidate_shape(fmt))
    # The selected format is dropped here, not stored: it already sits at the top
    # level of the dict this list rides on, and _candidate_ladder synthesizes it back
    # as rung 0. That keeps "rung 0 is the selected format" true by construction.
    selected_id = node.get("format_id")
    if ladder and ladder[0].get("format_id") == selected_id:
        ladder = ladder[1:]
    else:
        ladder = [c for c in ladder if c.get("format_id") != selected_id]
    return ladder[: _STREAM_CANDIDATES - 1]


# Two results this close to the wanted length are the same recording as far as a
# listener is concerned, so the tie goes to YouTube's own ranking rather than to a
# second of arithmetic: a master and its remaster differ by more than this.
_DURATION_TIE_SECS = 5


def select_search_entry(
    entries: list[Optional[YTDLEntry]],
    *,
    expected_duration: Optional[int] = None,
) -> Optional[YTDLEntry]:
    """The entry of a search result that would actually be played, or None if the
    result holds nothing playable.

    Prefers an entry carrying a `url` (the stream URL of a processed result, the
    watch URL of a flat one), falling back to the first non-playlist entry so an
    unrecognised shape still plays.

    `expected_duration` narrows a multi-result search to the entries closest to a
    length the caller already knows — Spotify's, for a track resolving by title,
    where the first hit is usually the music video. Entries carrying no duration
    are out of that comparison unless none of them carries one.

    Public because `just ytdl-formats` has to make the same choice, and two copies of
    this rule would drift.
    """
    playable = [
        entry for entry in entries if entry and entry.get("_type", None) != "playlist"
    ]
    if not playable:
        return None
    if expected_duration is not None:
        deltas = [
            (abs(int(secs) - expected_duration), entry)
            for entry in playable
            if isinstance(secs := entry.get("duration"), (int, float))
        ]
        if deltas:
            closest = min(delta for delta, _ in deltas)
            playable = [
                entry
                for delta, entry in deltas
                if delta <= closest + _DURATION_TIE_SECS
            ]
    return next((entry for entry in playable if entry.get("url")), playable[0])


# Every character RFC 3986 allows in a URI unencoded, percent included. A yt-dlp
# `url` outside this set needs quoting — a raw space or non-ASCII reaches here from
# the sites URLSource.OTHER allows. Inside it, re-quoting breaks a signed HLS path.
_URI_SAFE = re.compile(r"^[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")


def _probe_target(stream_url: str) -> URL:
    """The URL to probe. Pre-encoded when the string is already a valid URI, so yarl
    does not decode the %3D/%3B an HLS manifest signs inside its own path; quoted
    normally otherwise, since encoded=True would emit those bytes into the request
    line verbatim and earn a 400 for a URL ffmpeg would have played."""
    if _URI_SAFE.match(stream_url):
        return URL(stream_url, encoded=True)
    return URL(stream_url)


def _lift_thumbnail(info: dict[str, Any]) -> None:
    """Keep the one thumbnail URL callers render before `thumbnails` leaves with the
    other large collections. yt-dlp orders that list ascending by size, so the last
    entry is the largest; a `thumbnail` the extractor set itself wins."""
    if info.get("thumbnail"):
        return
    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list) and thumbs:
        last = thumbs[-1]
        if isinstance(last, dict) and isinstance(last.get("url"), str):
            info["thumbnail"] = last["url"]


# video id -> the loudness YouTube's player normalizes it against, from the player
# responses of the extraction this process is running. A pool worker runs one at a
# time, and _ytdlp_extract empties this before each.
# See docs/ARCHITECTURE.md#loudness-normalization.
_PLAYER_LOUDNESS: dict[str, float] = {}
# The wrapper capture_player_loudness installed, so a second call can tell.
_noting_player_loudness: Optional[Callable[..., Any]] = None


def _finite_lkfs(value: object) -> Optional[float]:
    """`value` as a loudness figure, or None. bool is an int, and a NaN would
    become the gain."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _note_player_loudness(player_responses: object) -> None:
    """Record `trackAbsoluteLoudnessLkfs` for every video these responses describe.
    Keyed by the response's own video id, and total over any shape: yt-dlp's
    internals are not a contract, and a figure is never worth an extraction."""
    if not isinstance(player_responses, list):
        return
    for response in player_responses:
        try:
            video_id = response["videoDetails"]["videoId"]
            lkfs = response["playerConfig"]["audioConfig"]["trackAbsoluteLoudnessLkfs"]
        except KeyError, TypeError:
            continue
        figure = _finite_lkfs(lkfs)
        if isinstance(video_id, str) and figure is not None:
            # Two places is all YouTube sends; the rest is its float32.
            _PLAYER_LOUDNESS.setdefault(video_id, round(figure, 2))


def capture_player_loudness() -> bool:
    """Have yt-dlp's YouTube extractor leave each video's loudness in
    _PLAYER_LOUDNESS, and answer whether it could. Idempotent.

    The seam is a private method of the pinned yt-dlp, so its absence is an answer
    rather than an error: the song is then measured by the scan.
    """
    global _noting_player_loudness
    from yt_dlp.extractor.youtube import YoutubeIE

    original = getattr(YoutubeIE, "_extract_player_responses", None)
    if original is None:
        return False
    if original is _noting_player_loudness:
        return True

    @functools.wraps(original)
    def noting(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        # (player_responses, player_url) today.
        if isinstance(result, tuple) and result:
            _note_player_loudness(result[0])
        return result

    _noting_player_loudness = noting
    setattr(YoutubeIE, "_extract_player_responses", noting)
    return True


def _lift_player_loudness(node: dict[str, Any]) -> None:
    """Put YouTube's figure for this video on its info-dict, when the format served
    is one the figure describes: the only audio track, or the default one of
    several. A `-drc` serve is a different signal, and falls to the scan."""
    lkfs = _PLAYER_LOUDNESS.get(str(node.get("id") or ""))
    if lkfs is None:
        return
    track = _ITAG_FORMAT_ID.fullmatch(str(node.get("format_id") or ""))
    if track is None:
        return
    numbered = track[0] != track[1]
    if numbered and "(default)" not in str(node.get("format_note") or ""):
        return
    node["loudness_lkfs"] = lkfs


def _lift_scan_url(node: dict[str, Any]) -> None:
    """Keep the URL of the served track's itag 249 before `formats` leaves: the
    retry ladder keeps three rungs, 251-140-250 on a typical video, so 249 is
    rarely one of them. Not for a song _lift_player_loudness already gave a figure,
    which is never scanned. See docs/ARCHITECTURE.md#when-a-song-is-measured."""
    served = _ITAG_FORMAT_ID.fullmatch(str(node.get("format_id") or ""))
    formats = node.get("formats")
    if served is None or not isinstance(formats, list) or "loudness_lkfs" in node:
        return
    # The track suffix, so a dub's scan reads the dub: `251-23` -> `249-23`.
    twin = "249" + served[0][len(served[1]) :]
    if twin == served[0]:
        return
    for fmt in formats:
        if isinstance(fmt, dict) and fmt.get("format_id") == twin and fmt.get("url"):
            node["scan_url"] = fmt["url"]
            return


def _slim_info(info: Any) -> Optional[YTDLExtractResult]:
    """Make a yt-dlp result cheap and safe to ship back from the worker:
    sanitize_info() reduces the live objects of a process=True info-dict to JSON
    primitives (without which every extraction fails to pickle), then the large
    unread collections are dropped, top level and per `entries` element — after
    the one thumbnail URL callers render, and the audio ladder the stream retry
    walks, are lifted out of them."""
    info = _sanitize_info(info)
    if not isinstance(info, dict):
        # extract_info and sanitize_info only ever return a dict or None.
        return None
    entries = info.get("entries")
    nodes = [info]
    if isinstance(entries, list):
        nodes.extend(entry for entry in entries if isinstance(entry, dict))
    for node in nodes:
        _lift_thumbnail(node)
        _lift_player_loudness(node)
        _lift_scan_url(node)
        candidates = _mine_audio_candidates(node)
        if candidates:
            node["audio_candidates"] = candidates
        for key in _UNUSED_INFO_COLLECTIONS:
            node.pop(key, None)
    # cast: the checker cannot verify yt-dlp's untyped dict conforms.
    return cast(YTDLExtractResult, info)


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtractRequest:
    """One yt-dlp extraction as a single picklable payload. kw_only because
    `download` and `process` are both bool and a positional pair could
    transpose silently."""

    url: str
    opts: Any
    download: bool = False
    # True at every call site: process=False does no format selection.
    process: bool = True
    # `url` is a music.youtube.com search page, read through _music_search
    # rather than extract_info.
    music_search: bool = False


def _ytdlp_extract(req: ExtractRequest) -> Optional[YTDLExtractResult]:
    """Extraction worker run in the process pool. Top-level so it is picklable."""
    url, opts = req.url, req.opts
    download, process = req.download, req.process
    capture_player_loudness()
    _PLAYER_LOUDNESS.clear()
    # YoutubeDL.__init__ keeps the params dict by reference and writes into it;
    # the copy keeps the opts profile immutable across a worker's extractions.
    try:
        ydl = youtube_dl.YoutubeDL(copy.copy(opts))
        if req.music_search:
            return _music_search(ydl, url)
        result = ydl.extract_info(url, download=download, process=process)
    except YoutubeDLError as e:
        # `from e`: the stdlib stringifies the chain into the parent's __cause__.
        raise _classify_ytdlp_error(e) from e
    # Slimmed here so the unpicklable payload never enters the result queue.
    return _slim_info(result)


# The section `sp=` names on a music search URL, as yt-dlp's own
# YoutubeMusicSearchURLIE._SECTIONS spells it: tracks only, each row carrying its
# artist and length.
_MUSIC_SONGS_PARAMS: Final[str] = "EgWKAQIIAWoKEAoQAxAEEAkQBQ=="
_MUSIC_SECTIONS_PATH: Final[tuple[Any, ...]] = (
    "contents", "tabbedSearchResultsRenderer", "tabs", 0, "tabRenderer", "content",
    "sectionListRenderer", "contents",
)  # fmt: skip
# Row kinds an unfiltered search labels a playable row with (hl=en). A songs-filtered
# row carries no label: its first segment is already the artist.
_MUSIC_ROW_KINDS: Final[frozenset[str]] = frozenset({"song", "video", "episode"})
_MUSIC_CLOCK_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


def _music_search(ydl: Any, url: str) -> YTDLExtractResult:
    """One music search POST, parsed by _music_search_entries. The request is the
    first page of yt-dlp's own `_search_results` (its client version, headers and
    retries); only the parse is ours, because yt-dlp's keeps a row's title alone and
    skips the top-result card. See docs/ARCHITECTURE.md#reading-music-search."""
    query_string = parse_qs(urlparse(url).query)
    query = (query_string.get("q") or [""])[0]
    data: dict[str, str] = {"query": query}
    params = (query_string.get("sp") or [""])[0]
    if params:
        data["params"] = params
    ie = ydl.get_info_extractor("YoutubeMusicSearchURL")
    response = ie._extract_response(
        item_id=f'query "{query}"',
        ep="search",
        query=data,
        default_client="web_music",
        check_get_keys=("contents",),
        ytcfg={},
        headers=ie.generate_api_headers(ytcfg={}, default_client="web_music"),
    )
    return {
        "_type": "playlist",
        "id": query,
        "title": query,
        "entries": list(_music_search_entries(response)),
    }


def _dig(node: Any, *path: Any) -> Any:
    """`node[path[0]][path[1]]…`, or None where the shape stops matching."""
    for step in path:
        if isinstance(node, list) and isinstance(step, int):
            node = node[step] if -len(node) <= step < len(node) else None
        elif isinstance(node, dict) and not isinstance(step, int):
            node = node.get(step)
        else:
            return None
    return node


def _music_segments(text: Any) -> list[str]:
    """A music subtitle's ` • `-separated segments, each joined from its runs."""
    segments: list[str] = [""]
    for run in _dig(text, "runs") or []:
        piece = run.get("text", "") if isinstance(run, dict) else ""
        if piece.strip() == "•":
            segments.append("")
        else:
            segments[-1] += piece
    return [segment.strip() for segment in segments if segment.strip()]


def _music_clock_secs(segment: str) -> Optional[int]:
    match = _MUSIC_CLOCK_RE.match(segment)
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)


def _music_entry(
    video_id: Any,
    title: Any,
    subtitle: Any,
    endpoint: Any,
    thumbnail: Any,
    *,
    top: bool,
) -> Optional[YTDLEntry]:
    """One playable result as a flat entry plus the music fields, or None for a row
    that is not a video (an album, an artist, a playlist)."""
    if not isinstance(video_id, str) or len(video_id) != _VIDEO_ID_LEN:
        return None
    segments = _music_segments(subtitle)
    kind = "song"
    if segments and segments[0].casefold() in _MUSIC_ROW_KINDS:
        kind = segments.pop(0).casefold()
    durations = [secs for s in segments if (secs := _music_clock_secs(s)) is not None]
    # An episode's first segment is its date; the show after it is its credit.
    credits = segments[1:] if kind == "episode" else segments
    credit = credits[0] if credits else ""
    video_type = str(
        _dig(
            endpoint,
            "watchEndpointMusicSupportedConfigs",
            "watchEndpointMusicConfig",
            "musicVideoType",
        )
        or ""
    ).removeprefix("MUSIC_VIDEO_TYPE_")
    thumbs = _dig(thumbnail, "musicThumbnailRenderer", "thumbnail", "thumbnails")
    entry: YTDLEntry = {
        "_type": "url",
        "ie_key": "Youtube",
        "id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": "".join(
            run.get("text", "")
            for run in _dig(title, "runs") or []
            if isinstance(run, dict)
        ),
        "artists": credit,
        "music_kind": kind,
        "music_video_type": video_type,
        "music_top": top,
    }
    if durations:
        entry["duration"] = durations[-1]
    thumb = _dig(thumbs, -1, "url") if isinstance(thumbs, list) else None
    if isinstance(thumb, str) and thumb:
        entry["thumbnail"] = thumb
    return entry


def _music_search_entries(response: Any) -> Iterator[YTDLEntry]:
    """The playable results of a music search response, top-result card first,
    each id once. Pure, so the parse is tested on recorded responses."""
    seen: set[str] = set()
    for section in _dig(response, *_MUSIC_SECTIONS_PATH) or []:
        card = _dig(section, "musicCardShelfRenderer")
        rows: list[Optional[YTDLEntry]] = []
        if isinstance(card, dict):
            endpoint = _dig(card, "title", "runs", 0, "navigationEndpoint")
            rows.append(
                _music_entry(
                    _dig(endpoint, "watchEndpoint", "videoId"),
                    card.get("title"),
                    card.get("subtitle"),
                    _dig(endpoint, "watchEndpoint"),
                    card.get("thumbnail"),
                    top=True,
                )
            )
        for shelf in ("itemSectionRenderer", "musicShelfRenderer"):
            for item in _dig(section, shelf, "contents") or []:
                row = _dig(item, "musicResponsiveListItemRenderer")
                if not isinstance(row, dict):
                    continue
                columns = [
                    _dig(column, "musicResponsiveListItemFlexColumnRenderer", "text")
                    for column in row.get("flexColumns") or []
                ]
                title = columns[0] if columns else None
                rows.append(
                    _music_entry(
                        _dig(row, "playlistItemData", "videoId"),
                        title,
                        columns[1] if len(columns) > 1 else None,
                        _dig(title, "runs", 0, "navigationEndpoint", "watchEndpoint"),
                        row.get("thumbnail"),
                        top=False,
                    )
                )
        for entry in rows:
            video_id = entry.get("id", "") if entry is not None else ""
            if entry is not None and video_id not in seen:
                seen.add(video_id)
                yield entry


async def _run_extract(req: ExtractRequest) -> Optional[YTDLExtractResult]:
    """The single call site for _ytdlp_extract. Both module-level names it reads
    (`ytdlp_pool`, `_ytdlp_extract`) are resolved per call, never captured —
    tests patch them."""
    return await ytdlp_pool.run(_ytdlp_extract, req)


def warn_if_cache_unwritable() -> None:
    """Warn at startup when yt-dlp's cache cannot be written. yt-dlp logs a
    PermissionError per store and carries on, so an unwritable directory persists
    nothing and every restart re-derives the player's signature functions."""
    root = os.path.expanduser(
        os.path.join(os.getenv("XDG_CACHE_HOME", "~/.cache"), "yt-dlp")
    )
    blocked = [d for d, _dirs, _files in os.walk(root) if not os.access(d, os.W_OK)]
    if blocked:
        log.warning(
            "yt-dlp cache is not writable, so it persists nothing",
            directories=blocked[:5],
            uid=os.getuid(),
        )


def warm_worker() -> None:
    """Handed to prewarm(), so it runs once per pool worker. The first YoutubeDL a
    process builds discovers plugins and probes for a JS runtime; measured at 136 ms
    against 61 ms for the next two in the same process, so paying the ~75 ms delta at
    startup keeps it off the first -play each worker serves. Top-level so it is
    picklable, like _ytdlp_extract."""
    # cast, as at every other yt-dlp boundary: the opts profiles are the plain dicts
    # yt-dlp accepts, against a params TypedDict the checker cannot match them to.
    youtube_dl.YoutubeDL(cast(Any, copy.copy(_YTDL_STREAM_OPTS)))


class _YtdlpLogger:
    """Routes yt-dlp's diagnostics into our logger. yt-dlp announces what
    precedes an outage as warnings (formats skipped for a missing PO token,
    SABR-only streaming, signature failures), so those are the early-warning
    system. Progress chatter goes nowhere."""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log.warning(f"yt-dlp: {msg}")

    def error(self, msg: str) -> None:
        log.error(f"yt-dlp: {msg}")


_YTDLP_LOGGER = _YtdlpLogger()

# Client strategy — re-verify on every yt-dlp bump. `default` is yt-dlp's own list
# (`tv_samsung,visionos` today) minus tv_samsung, whose URLs 403 until the info-dict's
# `available_at` and which the probe and ffmpeg fetch at once. visionos carries
# playback; for a made-for-kids or age-gated video it refuses, yt-dlp itself appends
# web_embedded (needs deno + yt-dlp-ejs and the bgutil token) and, for made-for-kids,
# ios_producer. `-tv_simply` guards a client upstream may restore.
# See docs/ARCHITECTURE.md#yt-dlp-client-strategy.
_EXTRACTOR_ARGS = {
    "youtube": {
        "player_client": ["default", "-tv_simply", "-tv_samsung"],
    },
    # Without this, a search or playlist extraction opens by downloading the
    # ~880 KB homepage for a ytcfg only cookie-authenticated playlists read, and
    # we send none: 0.35s of every search. youtube:search and youtube:tab both
    # read this key, so one entry covers both.
    "youtubetab": {"skip": ["webpage"]},
    # Set explicitly so a provider living elsewhere overrides via env, not code.
    "youtubepot-bgutilhttp": {"base_url": [config.POT_PROVIDER_URL]},
}

_YTDL_BASE_OPTS = {
    "quiet": True,  # diagnostics reach us via `logger`, not stdout
    "no_warnings": False,  # warnings are the early-warning system (_YtdlpLogger)
    "logger": _YTDLP_LOGGER,
    "noplaylist": True,
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "source_address": "0.0.0.0",
    "socket_timeout": 30,
    "extractor_args": _EXTRACTOR_ARGS,
    # No rm_cachedir: yt-dlp's JS player cache means the signature JS is fetched
    # only on a new player version, not per call.
}

# webpage_url → CDN stream URL. The 360p cap matters on the muxed rung: ffmpeg's
# -vn discards the picture, and plain `best` would stream ~120 MB of 1080p per
# song where 360p (itag 18 / HLS 93) carries the same mp4a audio. Bare `best` is
# the last rung, for videos with nothing ≤360p.
_YTDL_STREAM_OPTS = {
    **_YTDL_BASE_OPTS,
    "format": "bestaudio/best[height<=360]/best",
    "check_formats": False,
    "retries": 10,
}

# yt_source's unified extraction: one stream-opts call returns identity AND a
# playable URL, so both caches are written from one network round.
_YTDL_STREAM_SEARCH_OPTS = {
    **_YTDL_STREAM_OPTS,
    "default_search": "auto",
}

# yt_playlist: entry metadata without per-video stream extraction. extract_flat
# is "in_playlist", not True: a watch?v=…&list=… URL resolves to a url_result
# pointing at the playlist, and True stops there with no entries.
_YTDL_PLAYLIST_OPTS = {
    **_YTDL_BASE_OPTS,
    "noplaylist": False,
    "extract_flat": "in_playlist",
}


def _playlist_opts(request_id: Optional[str]) -> Any:
    """_YTDL_PLAYLIST_OPTS, plus the streaming hook when a card is watching.

    Built per call: the constant is a shared dict, and mutating it would leak one
    guild's callback into another guild's extraction. `lazy_playlist` is required
    rather than optional — without it the hook fires in one burst after every page
    is already fetched. See docs/ARCHITECTURE.md#progress-out-of-a-yt-dlp-worker.
    """
    if request_id is None:
        return _YTDL_PLAYLIST_OPTS
    return {
        **_YTDL_PLAYLIST_OPTS,
        "lazy_playlist": True,
        "match_filter": partial(_count_entry, request_id),
    }


# yt_source(flat=True): one search POST answering with id/title/duration/uploader and
# a thumbnail, with no watch page and no player call. The `process=True` it runs under
# is load-bearing — see docs/ARCHITECTURE.md#resolve-mode.
_YTDL_FLAT_SEARCH_OPTS = {
    **_YTDL_PLAYLIST_OPTS,
    "default_search": "auto",
}

# Legacy alias kept so any external callers that imported YTDL_OPTS still work.
YTDL_OPTS = _YTDL_STREAM_OPTS

# Search-query → identity cache lifetime, and the age past which a hit is still
# served but revalidated behind the reply. Entries are ~200 bytes and TTL'd, so
# eviction-safe; ranking drift is what the revalidation handles.
# See docs/ARCHITECTURE.md#source-cache-freshness.
_YT_SOURCE_TTL = 86400  # 24 hours
_YT_SOURCE_FRESH_SECS = 3600  # 1 hour

# Playlist entry-list cache lifetime. Short, and deliberately not the source cache's
# day: a playlist is editable, and the entry count and order are what the callers'
# `&index=` handling and every "Queued playlist — N songs" line are built from. It
# buys the two cases that hurt — the same collection pasted twice, and a re-paste
# inside the window, which at 5,547 entries is a 99s extraction.
_YT_PLAYLIST_TTL = 900  # 15 minutes

# Revalidations in flight. Module-level because the refresh outlives the command that
# noticed the staleness — the reply has already been served from the stale entry.
_SOURCE_REVALIDATIONS: set[asyncio.Task[Any]] = set()

# Ceiling on stream-URL caching. YouTube revokes well before the `expire` a URL
# carries, so this — not `expire` — keeps a dead URL from being replayed.
_STREAM_URL_MAX_TTL = 1800  # 30 minutes

# Consecutive UNCONFIRMED verdicts before the probe itself, not the URLs, is
# treated as the fault (blocked egress, DNS): past this, cached URLs are served
# as-is instead of dropped.
_UNCONFIRMED_STREAK_LIMIT = 3

# How long a PLAYABLE verdict stands in for a fresh probe. The resolve probes a URL
# and the play probes it again seconds later, against a signature good for half an
# hour. Short, because within it a revocation costs one ffmpeg spawn — `produced_audio`
# is what catches that, exactly as it does for a URL revoked between probe and read.
_PROBE_REUSE_SECS = 10.0

# Ceiling on how long an UNCONFIRMED URL may be cached. It is cached at all because
# probe failures are process-wide: declining the write would stop anything repopulating
# the cache and put every song through a fresh extraction. This bounds a wrong entry.
_UNCONFIRMED_STREAM_TTL = 120  # 2 minutes

# Fresh extractions one resolve may spend. A re-mint returns the same CDN host
# and format, so it cures a revoked signature and nothing else; yt-dlp already
# retries the player API internally. The cached-entry drop is not charged here.
_MAX_STREAM_EXTRACTIONS = 1

# Fields persisted in the stream URL cache.
_STREAM_CACHE_FIELDS = frozenset(
    {
        "url",
        "webpage_url",
        "title",
        "uploader",
        "uploader_url",
        "upload_date",
        "thumbnail",
        "description",
        "duration",
        "tags",
        "view_count",
        "like_count",
        "dislike_count",
        "abr",
        "asr",
        "acodec",
        # Absent reads as re-encode in _passthrough_codec, so a cache hit must
        # carry it or passthrough silently stops applying.
        "audio_channels",
        # WAV and AIFF report no acodec, so _encode_bitrate_kbps reads this too:
        # a cache hit without it silently drops those back to 128k.
        "ext",
        # A cache hit without it falls back to the scan, and its wait.
        "loudness_lkfs",
        # A cache hit without them leaves a livestream to the scan's header check.
        "is_live",
        "live_status",
        # Format shape, so cache hits stay attributable (_record_serving_format).
        "format_id",
        "protocol",
        "vcodec",
        # The mined fallback ladder, ~1.28 KB/rung, so a revoked URL costs a
        # sideways probe rather than a re-extraction. This key is TTL'd and
        # evictable, so it carries no golden-rule-12 obligation.
        "audio_candidates",
        # One more such URL; a cache hit without it scans the 251 that plays.
        "scan_url",
    }
)


# Once per format per process, so an outage does not warn on every song.
# Optional[str] because an info-dict can omit format_id.
_DEGRADED_FORMAT_WARNED: set[Optional[str]] = set()
# Same rule, for a YouTube Opus itag the passthrough allowlist does not name.
_UNKNOWN_OPUS_ITAG_WARNED: set[str] = set()
# YouTube's audio-itag space is a few dozen wide, so this is a backstop against a
# serve that is not an itag at all rather than an expected bound.
_MAX_UNKNOWN_OPUS_ITAGS: Final[int] = 64


def _record_serving_format(data: YTDLVideoMetadata) -> None:
    """Record the shape of the format a song will play from. yt-dlp strips
    per-format client attribution, so the shape is the signal: audio-only
    (vcodec "none") is healthy, muxed or HLS means the primary stopped serving
    and a fallback took over — one warning, since playback continues. A missing
    vcodec (older cache entries) counts as healthy."""
    span = trace.get_current_span()
    format_id = data.get("format_id")
    span.set_attribute("ytdl.format_id", str(format_id))
    span.set_attribute("ytdl.protocol", str(data.get("protocol")))
    audio_only = data.get("vcodec") in (None, "none")
    span.set_attribute("ytdl.audio_only", audio_only)
    # Whether this serve is eligible for the remux path, attributed here rather than
    # only at construction, so a guild that stopped getting passthrough is visible
    # alongside the format that replaced it.
    span.set_attribute(
        "ytdl.opus_passthrough", _passthrough_codec(data, filtered=False) is not None
    )
    if not audio_only and format_id not in _DEGRADED_FORMAT_WARNED:
        _DEGRADED_FORMAT_WARNED.add(format_id)
        log.warning(
            f"songs are being served a muxed A/V format "
            f"(format_id={format_id}, protocol={data.get('protocol')}) — the "
            "audio-only primary is degraded and the player is on the fallback ladder"
        )
    _warn_unknown_opus_itag(data)


def _warn_unknown_opus_itag(data: YTDLVideoMetadata) -> None:
    """Say so when YouTube serves an Opus format the allowlist does not cover.

    That serve is re-encoded, spending a lossy generation on a source that could
    have been copied. Scoped to a format_id that leads with an itag, which is what
    YouTube's are and what SoundCloud's named `http_opus` rungs are not. Once per
    format id per process, and never for a serve the gate accepted.
    Response: see docs/ARCHITECTURE.md#an-unknown-opus-itag.
    """
    format_id = str(data.get("format_id") or "")
    if not _ITAG_LED_FORMAT_ID.fullmatch(format_id):
        return
    if format_id in _UNKNOWN_OPUS_ITAG_WARNED:
        return
    if _passthrough_itag(format_id) in _PASSTHROUGH_FORMAT_IDS:
        # Covered, so not the thing this warns about. The gate also refuses a
        # covered format whose cache entry predates `audio_channels`, which
        # _STREAM_CACHE_FIELDS expects for the stream TTL after a deploy.
        return
    if not str(data.get("acodec") or "").startswith("opus"):
        return
    if _passthrough_codec(data, filtered=False) is not None:
        return
    if len(_UNKNOWN_OPUS_ITAG_WARNED) < _MAX_UNKNOWN_OPUS_ITAGS:
        _UNKNOWN_OPUS_ITAG_WARNED.add(format_id)
    log.warning(
        f"YouTube served Opus format {format_id}, which is not in the passthrough "
        f"allowlist ({sorted(_PASSTHROUGH_FORMAT_IDS)}), so the song was "
        f"re-encoded instead of copied (audio_channels="
        f"{data.get('audio_channels')}) — see ARCHITECTURE.md#an-unknown-opus-itag"
    )


# Lossless by codec, and by container for the two that report no codec at all:
# yt-dlp infers `acodec` from the extension only for aac/opus/mp3/flac/vorbis, so a
# direct WAV arrives with acodec=None. Which containers count, and why m4a is not
# one of them: docs/ARCHITECTURE.md#encoder-mode.
_LOSSLESS_ACODECS = frozenset({"flac", "alac"})
_LOSSLESS_EXTS = frozenset({"flac", "wav", "aiff", "aif"})
# Discord's own ceiling. libopus caps a packet at 1276 B, so the largest 20 ms
# datagram is 1320-1324 B of UDP payload once DAVE's frame trailer and discord.py's
# RTP header, nonce and Poly1305 tag are on it. See docs/ARCHITECTURE.md#encoder-mode.
_ENCODE_BITRATE_CAP_KBPS = 384
# discord.py's default, which it emits as `-b:a 128k` with or without us.
_DEFAULT_ENCODE_KBPS = 128


def _encode_bitrate_kbps(
    data: YTDLVideoMetadata, *, channel_bitrate: Optional[int]
) -> Optional[int]:
    """The encoder bitrate to ask for, or None to leave discord.py's 128k.

    Only for a source that is actually lossless, where it buys 2 dB at 256k
    (39.6 -> 41.5 measured). An Opus serve gains 0.0-0.3 dB, because the encode
    saturates on what the source already threw away; an AAC one gains 0.6-2.0 dB,
    which does not pay for doubling its voice traffic.
    See docs/ARCHITECTURE.md#encoder-mode.
    """
    if not channel_bitrate:
        return None
    lossless = (
        data.get("acodec") in _LOSSLESS_ACODECS or data.get("ext") in _LOSSLESS_EXTS
    )
    if not lossless:
        return None
    kbps = min(channel_bitrate // 1000, _ENCODE_BITRATE_CAP_KBPS)
    # Below the default is not an improvement, and equal to it is not a change.
    return kbps if kbps > _DEFAULT_ENCODE_KBPS else None


@dataclass(frozen=True, slots=True, kw_only=True)
class Loudness:
    """One song's measured level: integrated loudness in LUFS and true peak in
    dBFS, both as ffmpeg's ebur128 summary reports them."""

    i: float
    peak: float
    # Seconds of the song the reading covers when it is a prefix of it; None when
    # the scan read the whole song.
    covered_secs: Optional[float] = None

    def to_cache(self) -> dict[str, float]:
        """The ytdl:loudness entry that holds this reading."""
        value = {"i": self.i, "peak": self.peak}
        if self.covered_secs is not None:
            value["covered"] = self.covered_secs
        return value

    @classmethod
    def from_cache(cls, value: object) -> Optional[Loudness]:
        """The reading an entry holds, or None for one that holds none."""
        if not isinstance(value, dict) or "i" not in value or "peak" not in value:
            return None
        try:
            covered = value.get("covered")
            return cls(
                i=float(value["i"]),
                peak=float(value["peak"]),
                covered_secs=None if covered is None else float(covered),
            )
        except TypeError, ValueError:
            return None


# ebur128's summary block, printed at info level once the stream ends. Anchored per
# line, because the same words appear in its per-frame log.
_LOUDNESS_LINE = re.compile(r"^\s*(I|Peak):\s+(-?[\d.]+)\s+(?:LUFS|dBFS)\s*$", re.M)

# A month. What a song measures does not change, so the only reason to re-measure is
# that the entry is cheap to lose, not that it goes stale. TTL'd and evictable, so it
# carries none of the non-evictable-key obligations.
_LOUDNESS_TTL: Final[int] = 30 * 86400

# An hour, for "this one did not measure" and for a reading cut short by the scan's
# deadline: without it every play re-pays the scan, and an hour is short enough that
# a transient failure or a slow fetch heals.
_LOUDNESS_UNMEASURED_TTL: Final[int] = 3600

# A song longer than this is measured from its first twenty minutes. On nine 43-150
# minute mixes, albums, concerts and a podcast that prefix landed within 1.1 LU of
# the whole, against up to 9.8 LU off the target unmeasured; re-scanning reads the
# same prefix, so it is cached like a whole song. See docs/ARCHITECTURE.md#long-songs.
_SCAN_MAX_AUDIO_SECS: Final[float] = 1200.0
# All a scan may spend once it holds a slot. Past it ffmpeg is told to stop and prints
# the summary of what it read, which is kept if it covers _PARTIAL_MIN_SECS.
_SCAN_DEADLINE_SECS: Final[float] = 30.0
# ffmpeg exited 18 ms after SIGINT, measured; this only bounds one that does not.
_SCAN_STOP_GRACE_SECS: Final[float] = 2.0
# How long a first SIGINT gets before the second (_interrupt).
_SCAN_SECOND_SIGNAL_SECS: Final[float] = 0.25
# Ten minutes landed within 2.5 LU of the whole on the same nine.
_PARTIAL_MIN_SECS: Final[float] = 600.0
# ffmpeg's closing progress line, printed even under -nostats: how much it read.
_SCAN_TIME = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")

# Sample peak, which is the one `alimiter` holds the ceiling on, and it costs what
# asking for no peak costs: 0.35 s against 0.82 s for `peak=true` on a 3½-minute
# song, measured.
_SCAN_FILTER: Final[str] = "ebur128=framelog=quiet:peak=sample"

# The play path's reconnect flags as argv: YTDL.FFMPEG_OPTS joins them into its
# before_options, and the loudness scan passes them as they are.
_RECONNECT_ARGS: Final[tuple[str, ...]] = (
    "-reconnect",
    "1",
    "-reconnect_streamed",
    "1",
    "-reconnect_delay_max",
    "5",
    "-reconnect_on_http_error",
    "5xx",
)


# googlevideo serves one request for more than this at about twice realtime, from
# its first byte; yt-dlp chunks its own downloads at the same size.
# See docs/ARCHITECTURE.md#loudness-normalization.
_SCAN_RANGE_BYTES: Final[int] = 10 << 20
# How many dead connections or 5xx answers one ranged scan rides out.
_SCAN_FETCH_RETRIES: Final[int] = 2


# How many scans run at once, process-wide. One CPU-bound scan keeps about two cores
# busy (ffmpeg's demux, decode and filter threads); two leave most of a small host
# to playback. See docs/ARCHITECTURE.md#when-a-song-is-measured.
_SCAN_CONCURRENCY: Final[int] = 2
_scan_slot = LoopSemaphore(lambda: _SCAN_CONCURRENCY)


def _loudness_cache_key(webpage_url: str) -> str:
    return f"ytdl:loudness:v1:{webpage_url}"


def _ranged_scan_size(stream_url: str) -> Optional[int]:
    """The byte size of a googlevideo file, which is what a scan needs to ask for
    it in ranges, or None for any other URL."""
    parsed = urlparse(stream_url)
    if not (parsed.hostname or "").endswith(".googlevideo.com"):
        return None
    try:
        return int(parse_qs(parsed.query)["clen"][0])
    except KeyError, ValueError:
        return None


async def _feed_ranges(stream_url: str, size: int, stdin: asyncio.StreamWriter) -> None:
    """Write a googlevideo file to the scan's stdin, fetched in ranges small
    enough to be served at full speed.

    A dead connection or a 5xx resumes at the byte it reached, up to
    _SCAN_FETCH_RETRIES times; any other answer than the range asked for raises.
    stdin is closed either way, which is what lets ffmpeg finish.
    """
    session = _get_probe_session()
    # The scan's own timeout bounds this; the session's backstop would undercut it.
    timeout = aiohttp.ClientTimeout(total=None)
    sent = deaths = 0
    try:
        while sent < size:
            last = min(sent + _SCAN_RANGE_BYTES, size) - 1
            try:
                async with session.get(
                    _probe_target(stream_url),
                    headers={"Range": f"bytes={sent}-{last}"},
                    timeout=timeout,
                ) as response:
                    if response.status != 206:
                        # A 200 is the whole file again, from byte 0.
                        raise aiohttp.ClientResponseError(
                            response.request_info,
                            response.history,
                            status=response.status,
                            message="the range was not served",
                        )
                    async for chunk in response.content.iter_any():
                        stdin.write(chunk)
                        await stdin.drain()
                        sent += len(chunk)
            except aiohttp.ClientError as e:
                refused = isinstance(e, aiohttp.ClientResponseError) and e.status < 500
                deaths += 1
                if refused or deaths > _SCAN_FETCH_RETRIES:
                    raise
    finally:
        stdin.close()


class _EndlessInput(Exception):
    """ffmpeg found no duration in a source yt-dlp did not call live: a radio
    stream, which a scan would read until its deadline."""


async def _read_scan_output(stderr: asyncio.StreamReader, live_gate: bool) -> bytes:
    """Everything a scan prints. With `live_gate`, its input header is read first
    and `Duration: N/A` raises _EndlessInput at once — measured: a direct MP3 prints
    an estimated duration, an Icecast stream N/A."""
    if not live_gate:
        return await stderr.read()
    head = bytearray()
    while line := await stderr.readline():
        head += line
        if b"Duration:" in line:
            if b"Duration: N/A" in line:
                raise _EndlessInput
            break
    return bytes(head) + await stderr.read()


async def _run_scan(
    process: asyncio.subprocess.Process,
    stream_url: str,
    feed_bytes: Optional[int],
    live_gate: bool,
) -> tuple[bytes, bool]:
    """Drive one scan to its end or its deadline: what ffmpeg printed, and whether
    it was stopped early. stderr is read throughout — a pipe nobody drains stops
    ffmpeg, which stops it reading stdin. A feed that fails raises."""
    assert process.stderr is not None
    printed = asyncio.create_task(_read_scan_output(process.stderr, live_gate))
    feed: Optional[asyncio.Task[None]] = None
    if feed_bytes is not None:
        assert process.stdin is not None
        feed = asyncio.create_task(_feed_ranges(stream_url, feed_bytes, process.stdin))
    stopped = False
    try:
        try:
            async with asyncio.timeout(_SCAN_DEADLINE_SECS) as deadline:
                if feed is not None:
                    await asyncio.shield(feed)
                await asyncio.shield(printed)
        except TimeoutError:
            if not deadline.expired():
                raise
            stopped = True
            # The end of its input, or SIGINT: either way ffmpeg finishes the
            # stream it has and prints the summary of it.
            if feed is not None and not feed.done():
                await cancel_task(feed)
            else:
                await _interrupt(process, printed)
            async with asyncio.timeout(_SCAN_STOP_GRACE_SECS):
                await asyncio.shield(printed)
        # Its summary is in hand; one that lingers past this is killed below.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_SCAN_STOP_GRACE_SECS):
                await process.wait()
        return printed.result(), stopped
    finally:
        await cancel_task(feed)
        await cancel_task(printed)


async def _interrupt(
    process: asyncio.subprocess.Process, printed: asyncio.Task[bytes]
) -> None:
    """Tell ffmpeg to finish what it has. It reads a first SIGINT only between
    packets, so one blocked on a stalled fetch needs a second to break the read —
    measured on 7.1.5 and 9.0.2. A third would abort it without the summary."""
    for _ in range(2):
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal.SIGINT)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_SCAN_SECOND_SIGNAL_SECS):
                await asyncio.shield(printed)
                return


def _scan_covered_secs(stderr: str) -> Optional[float]:
    """How much audio a scan read, from ffmpeg's closing progress line."""
    found = _SCAN_TIME.findall(stderr)
    if not found:
        return None
    hours, minutes, seconds = found[-1]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def parse_ebur128_summary(stderr: str) -> Optional[Loudness]:
    """The I and Peak of an ebur128 summary, or None when either is missing —
    which is what a scan that died mid-stream looks like, and is not a level."""
    found = {key: value for key, value in _LOUDNESS_LINE.findall(stderr)}
    if "I" not in found or "Peak" not in found:
        return None
    try:
        return Loudness(i=float(found["I"]), peak=float(found["Peak"]))
    except ValueError:
        return None


def normalize_gain_db(lufs: float) -> float:
    """The gain that puts a song of this integrated loudness on the target,
    clamped."""
    lo, hi = _LOUDNESS_GAIN_CLAMP_DB
    return max(lo, min(hi, _LOUDNESS_TARGET_LUFS - lufs))


# cache key -> the scan measuring that song right now. Callers join it through a
# shield, so one waiter's cancellation never stops a scan another is waiting for.
# See docs/ARCHITECTURE.md#when-a-song-is-measured.
_INFLIGHT_SCANS: dict[str, asyncio.Future[Optional[Loudness]]] = {}


async def measure_loudness(
    stream_url: str,
    webpage_url: str,
    redis: Optional[aioredis.Redis],
    *,
    duration: Optional[float] = None,
    wait: Optional[float] = None,
) -> Optional[Loudness]:
    """How loud this song is, from the cache when it has been measured before.

    None means "play it at its own level": a failed scan, no summary in what ffmpeg
    printed, or a scan still running after `wait` seconds. Never raises — a level
    is an improvement to a play, not a precondition for one.

    The scan itself is one task per song, shared by every caller: giving up on it
    (`wait`, or a cancellation) leaves it running to its own bound, and what it
    measures is cached for the next play.
    """
    span = trace.get_current_span()
    cache_key = _loudness_cache_key(webpage_url)
    cached = await cache_get(redis, cache_key)
    if isinstance(cached, dict) and cached.get("unmeasured"):
        span.set_attribute("ytdl.loudness_source", "cached-unmeasured")
        return None
    measured = Loudness.from_cache(cached)
    if measured is not None:
        span.set_attribute("ytdl.loudness_source", "cache")
        span.set_attribute("ytdl.loudness_lufs", measured.i)
        return measured

    job = _INFLIGHT_SCANS.get(cache_key)
    if job is None:
        job = start_single_flight(
            _INFLIGHT_SCANS,
            cache_key,
            _loudness_scan(stream_url, webpage_url, redis, duration),
            f"loudness scan crashed for {webpage_url}",
        )
    else:
        span.set_attribute("ytdl.loudness_joined_scan", True)
    try:
        async with asyncio.timeout(wait):
            measured = await asyncio.shield(job)
    except TimeoutError:
        span.set_attribute("ytdl.loudness_source", "pending")
        return None
    except asyncio.CancelledError:
        # The job itself was cancelled (shutdown), not this caller: no level.
        task = asyncio.current_task()
        if job.cancelled() and task is not None and not task.cancelling():
            return None
        raise
    span.set_attribute("ytdl.loudness_source", "scan" if measured else "none")
    if measured is not None:
        span.set_attribute("ytdl.loudness_lufs", measured.i)
    return measured


@_tracer.start_as_current_span("ytdl.loudness_scan")
async def _loudness_scan(
    stream_url: str,
    webpage_url: str,
    redis: Optional[aioredis.Redis],
    duration: Optional[float],
) -> Optional[Loudness]:
    """Measure one song with ffmpeg's ebur128 and cache the answer either way.

    It runs as a job of its own under a span of its own: it outlives the span of the
    caller that started it, and an ended span drops every attribute written to it.
    The child is spawned with asyncio, not run in an executor, so a cancellation
    KILLS it — which only the process's own shutdown does, since every caller
    joins through a shield.
    """
    span = trace.get_current_span()
    span.set_attribute("ytdl.url", webpage_url)
    cache_key = _loudness_cache_key(webpage_url)
    process: Optional[asyncio.subprocess.Process] = None
    stderr = b""
    stopped = False
    failure: Optional[str] = None
    capped = duration is not None and duration > _SCAN_MAX_AUDIO_SECS
    # A googlevideo file over the range is fetched here and piped in: ffmpeg's one
    # request for it is throttled past any deadline this scan has. A capped one is
    # fed the same share of its bytes as of its length: the serves are near-
    # constant bitrate. Anything else ffmpeg reads itself, with the play path's
    # reconnects, and stops at the cap on its own.
    size = _ranged_scan_size(stream_url) or 0
    ranged = size > _SCAN_RANGE_BYTES
    feed_bytes: Optional[int] = None
    if ranged:
        feed_bytes = (
            min(size, math.ceil(size * _SCAN_MAX_AUDIO_SECS / duration))
            if capped and duration
            else size
        )
        source: tuple[str, ...] = ("-i", "pipe:0")
    else:
        cap = f"{_SCAN_MAX_AUDIO_SECS:g}"
        source = (*_RECONNECT_ARGS, "-t", cap, "-i", stream_url)
    # The process-wide bound holds the fetch and the decode, not the bookkeeping;
    # the scan's deadline starts once it holds a slot.
    queued = time.monotonic()
    async with _scan_slot():
        span.set_attribute(
            "ytdl.loudness_scan_queued_secs", round(time.monotonic() - queued, 3)
        )
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-nostats",
                "-loglevel",
                "info",
                *source,
                "-vn",
                "-af",
                _SCAN_FILTER,
                "-f",
                "null",
                "-",
                stdin=asyncio.subprocess.PIPE if ranged else None,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            stderr, stopped = await _run_scan(
                process, stream_url, feed_bytes, live_gate=duration is None
            )
        except _EndlessInput:
            failure = "ffmpeg found no duration: a live stream"
        except aiohttp.ClientResponseError as e:
            # Not its repr, which carries the signed URL.
            failure = f"HTTP {e.status} for a range"
        except (TimeoutError, OSError, aiohttp.ClientError, ProbeSessionClosed) as e:
            failure = repr(e)
        finally:
            # A failure, a stop that did not end it and a cancellation all land here,
            # and each leaves a child holding a CDN connection. kill(), not
            # terminate(): this one has no cleanup to do.
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

    printed = stderr.decode("utf-8", "replace")
    measured = None if failure else parse_ebur128_summary(printed)
    covered = _scan_covered_secs(printed)
    short = covered is None or covered < _PARTIAL_MIN_SECS
    if measured is not None and stopped and short:
        failure = f"stopped at its deadline after {covered or 0.0:.0f}s of audio"
        measured = None
    if measured is None:
        log.warning(
            f"loudness scan failed for {webpage_url}: {failure}"
            if failure
            else f"loudness scan printed no summary for {webpage_url}"
        )
        span.set_attribute("ytdl.loudness_scan_failed", True)
        await cache_set(
            redis, cache_key, {"unmeasured": True}, _LOUDNESS_UNMEASURED_TTL
        )
        return None
    if stopped or capped:
        covered = covered if covered is not None else _SCAN_MAX_AUDIO_SECS
        measured = replace(measured, covered_secs=covered)
        span.set_attribute("ytdl.loudness_covered_secs", covered)
    span.set_attribute("ytdl.loudness_lufs", measured.i)
    span.set_attribute("ytdl.loudness_scan_stopped", stopped)
    # A reading cut short by the deadline is a slow fetch's, retried within the
    # hour; a capped one is what every re-scan would read again.
    ttl = _LOUDNESS_UNMEASURED_TTL if stopped else _LOUDNESS_TTL
    await cache_set(redis, cache_key, measured.to_cache(), ttl)
    return measured


def _player_loudness(data: YTDLVideoInfo) -> Optional[float]:
    """YouTube's own figure for this song in LUFS, when the extraction carried one.
    Re-validated because it has been through the stream cache."""
    lkfs = _finite_lkfs(data.get("loudness_lkfs"))
    if lkfs is None:
        return None
    span = trace.get_current_span()
    span.set_attribute("ytdl.loudness_source", "youtube")
    span.set_attribute("ytdl.loudness_lufs", lkfs)
    return lkfs


# yt-dlp's live_status values for a stream with no end yet.
_LIVE_STATUSES: Final = frozenset({"is_live", "is_upcoming", "post_live"})


def _scan_target(data: YTDLVideoInfo) -> Optional[str]:
    """The URL a scan of this song reads, or None when it is not to be scanned.
    Livestreams never are: the scan would read until its bound and measure whatever
    it happened to catch. A song with no duration that yt-dlp does not call live — a
    direct file — is scanned, and the scan itself refuses one ffmpeg finds endless."""
    if not data.get("url"):
        return None
    if data.get("is_live") or data.get("live_status") in _LIVE_STATUSES:
        return None
    return _smallest_opus_url(data) or data["url"]


def _smallest_opus_url(data: YTDLVideoInfo) -> Optional[str]:
    """The served track's itag 249, which the worker lifted. Its integrated
    loudness matched 251's within 0.1 LU on eleven videos at 35-42 % of the bytes;
    its sample peak reads up to 2.9 dB higher, which only the span reports. A song
    promoted onto a `-drc` rung keeps the lift but is scanned as served.
    See docs/ARCHITECTURE.md#when-a-song-is-measured."""
    if _ITAG_FORMAT_ID.fullmatch(str(data.get("format_id") or "")) is None:
        return None
    return data.get("scan_url")


async def _song_loudness(
    data: YTDLVideoInfo,
    webpage_url: str,
    redis: Optional[aioredis.Redis],
    *,
    wait: Optional[float] = None,
) -> tuple[Optional[float], Optional[Loudness]]:
    """The integrated loudness to normalize this song by, and the scan's reading
    when a scan supplied it. YouTube's own figure costs nothing, so the scan is for
    a song without one; (None, None) for a song not to be scanned, or not measured
    within `wait`."""
    lufs = _player_loudness(data)
    if lufs is not None:
        return lufs, None
    target = _scan_target(data)
    if target is None:
        return None, None
    measured = await measure_loudness(
        target, webpage_url, redis, duration=data.get("duration"), wait=wait
    )
    return (None, None) if measured is None else (measured.i, measured)


def _source_cache_key(search: str) -> str:
    """The ytdl:source key for a query. Case-folded so "Destiny" and "destiny " reach
    one entry — but never for a link, scheme-less or not, as parse_url reads one:
    YouTube video ids are case-sensitive, so `?v=aB` and `?v=Ab` would share an entry
    and the second would be served the first's song for the whole TTL."""
    query = search.strip()
    return f"ytdl:source:{query if is_link(query) else query.lower()}"


def _source_entry_is_stale(cached: Any) -> bool:
    """Whether a source-cache hit is past _YT_SOURCE_FRESH_SECS and worth refreshing
    behind the reply. An entry from a build that stamped nothing reads as fresh — it
    carries that build's one-hour TTL too, so it expires before this could matter, and
    reading it as stale would revalidate every entry in the cache once on deploy."""
    stamped = cached.get("cached_at") if isinstance(cached, dict) else None
    if not isinstance(stamped, (int, float)):
        return False
    return time.time() - stamped > _YT_SOURCE_FRESH_SECS


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceIdentity:
    """What a resolve learns about a song before any format is chosen: the five fields
    ytdl:source stores and the enqueue card shows. kw_only — title, uploader and
    thumbnail are adjacent strings that would transpose silently."""

    webpage_url: str
    title: str
    duration: Optional[int]
    uploader: Optional[str]
    thumbnail: Optional[str]


def _identity_to_wire(identity: SourceIdentity) -> dict[str, Any]:
    """One definition of a cached identity's wire shape, shared by the source cache
    and the playlist cache so neither can drift from what reads it back."""
    return {
        "webpage_url": identity.webpage_url,
        "title": identity.title,
        "duration": identity.duration,
        "uploader": identity.uploader,
        "thumbnail": identity.thumbnail,
    }


def _identity_from_wire(entry: dict[str, Any]) -> SourceIdentity:
    """Rebuild a cached identity. Explicit `.get()`s rather than `SourceIdentity(**entry)`
    so an entry written before a field existed still parses."""
    return SourceIdentity(
        webpage_url=entry.get("webpage_url", ""),
        title=entry.get("title", ""),
        duration=entry.get("duration"),
        uploader=entry.get("uploader"),
        thumbnail=entry.get("thumbnail"),
    )


def _source_cache_value(
    identity: SourceIdentity, *, via_music: bool = False
) -> dict[str, Any]:
    """A source-cache entry: the identity plus the stamp _source_entry_is_stale reads.
    `via_music` marks an answer music search gave in place of the ask's own search,
    which a revalidation would replace with what that search finds."""
    value = {**_identity_to_wire(identity), "cached_at": time.time()}
    if via_music:
        value["via"] = "music"
    return value


def _playlist_cache_key(url: str) -> str:
    """Keyed on the playlist's `list=` id rather than the pasted URL: one collection
    arrives as /playlist?list=X, as a watch link carrying `&index=`, and with a `&t=`
    on it, and those must share an entry rather than fragmenting the cache per entry
    point. A URL carrying no `list=` falls back to itself. Versioned with the value:
    v3 holds the title and the unavailable count beside the entries, and a Mix
    without its repeats."""
    list_id = parse_qs(urlparse(url).query).get("list", [""])[0]
    return f"ytdl:playlist:v3:{list_id or url}"


# The only formats this bot remuxes rather than re-encodes: YouTube's 20ms-framed
# Opus itags. The allowlist IS the frame-duration check, since the info-dict reports
# no frame duration and "opus" alone cannot be trusted to mean 20ms.
_PASSTHROUGH_FORMAT_IDS = frozenset({"249", "250", "251"})
# A YouTube audio format id: the itag, and `-N` on a video with several audio
# tracks, where N numbers the track and the encode is the itag's own.
_ITAG_FORMAT_ID = re.compile(r"(\d+)(?:-\d+)?", re.ASCII)
# Anything YouTube-shaped, which also takes in a suffix the allowlist cannot speak
# for (`251-drc`).
_ITAG_LED_FORMAT_ID = re.compile(r"\d+(?:-.+)?", re.ASCII)


def _passthrough_itag(format_id: object) -> Optional[str]:
    """The itag of a format id the allowlist can speak for, or None: `251`, and
    `251-23` alike. See docs/ARCHITECTURE.md#audio-pipeline."""
    match = _ITAG_FORMAT_ID.fullmatch(str(format_id or ""))
    return match[1] if match else None


# OpusHead + OpusTags, which RFC 7845 mandates at the head of every Ogg Opus stream.
# discord.py yields them from read() like audio, so YTDL discounts exactly two.
_OGG_HEADER_PACKETS = 2


# EBU R128 target. YouTube's own reference, which is why most tracks move by a
# decibel or two rather than being rebuilt: matching it also matches what a listener
# hears on YouTube itself.
_LOUDNESS_TARGET_LUFS: Final[float] = -14.0
# What a measured song's gain is allowed to be. Past these a track is not merely
# quiet — it is a field recording or a mastering error, and moving it by 30 dB
# amplifies its noise floor into the room.
_LOUDNESS_GAIN_CLAMP_DB: Final[tuple[float, float]] = (-20.0, 12.0)
# The ceiling every loudness mode applies, and the headroom a gain is read against.
# Sample peak, which is what alimiter holds.
_PEAK_CEILING_DBFS: Final[float] = -1.0
# The same ceiling in the linear unit the filter takes, so the two cannot drift.
# `level=disabled` holds it to a ceiling rather than a leveller, and `latency=1`
# aligns the lookahead so everything under the ceiling comes through unchanged.
# Both measured in the ffmpeg tier. See docs/ARCHITECTURE.md#loudness-normalization.
_PEAK_LIMITER: Final[str] = (
    f"alimiter=limit={10 ** (_PEAK_CEILING_DBFS / 20):.3f}:level=disabled:latency=1"
)


def _audio_filters(
    volume: float,
    loudness: LoudnessMode = LoudnessMode.OFF,
    gain_db: Optional[float] = None,
) -> list[str]:
    """The -filter:a chain for one song, in application order.

    The ONLY place a filter enters the argv. _passthrough_codec refuses whenever
    this is non-empty, so a filter added here disables the remux path by
    construction rather than by a second test that could disagree with it.

    Volume, then the measured gain, then the ceiling: a limiter has to cap the
    signal the listener actually receives, so a guild playing at 200 % is capped
    after its gain rather than before it. NORMALIZE without a gain — the scan
    failed or timed out — still takes the ceiling, and the song plays at its own
    level. See docs/ARCHITECTURE.md#loudness-normalization.
    """
    filters = []
    if volume != 1.0:
        filters.append(f"volume={volume}")
    if loudness is LoudnessMode.NORMALIZE and gain_db is not None:
        filters.append(f"volume={gain_db:.1f}dB")
    if loudness is not LoudnessMode.OFF:
        filters.append(_PEAK_LIMITER)
    return filters


def _passthrough_codec(data: YTDLVideoMetadata, *, filtered: bool) -> Optional[str]:
    """ "copy" when this song can be remuxed instead of re-encoded, else None, which
    leaves discord.py's `-c:a libopus` default.

    All four clauses are load-bearing, because `-c:a copy` also discards the
    `-ac 2 -ar 48000 -b:a 128k` discord.py always passes: ffmpeg refuses copy
    alongside a filtergraph, a >2-channel serve reaches Discord as multistream that
    clients decode only the front pair of, and the itag allowlist stands in for the
    frame duration the info-dict does not report. Absent fields mean re-encode.

    `filtered` is whether _audio_filters produced anything, not a re-derivation of
    why. ffmpeg exits 234 with zero bytes on copy-plus-filtergraph, which the player
    reports as a refused stream and spends the whole retry budget on.

    See docs/ARCHITECTURE.md#audio-pipeline.
    """
    if filtered:
        return None
    if not str(data.get("acodec") or "").startswith("opus"):
        return None
    if data.get("audio_channels") not in (1, 2):
        return None
    if _passthrough_itag(data.get("format_id")) not in _PASSTHROUGH_FORMAT_IDS:
        return None
    return "copy"


def _stream_cache_key(webpage_url: str) -> str:
    return f"ytdl:stream:{webpage_url}"


def _stream_url_ttl(stream_url: str) -> Optional[int]:
    """How long a stream URL may be cached, or None when it is not worth caching.
    `expire` is a query param on https formats but a path segment
    (`/expire/<epoch>/`) on the HLS manifests the muxed rung serves; missing
    either leaves that rung re-extracting on every play."""
    try:
        parsed = urlparse(stream_url)
        expire = int(parse_qs(parsed.query).get("expire", [0])[0])
        if not expire:
            match = re.search(r"/expire/(\d+)(?:/|$)", parsed.path)
            expire = int(match.group(1)) if match else 0
        ttl = min(expire - int(time.time()) - 1800, _STREAM_URL_MAX_TTL)
        return ttl if ttl > 60 else None
    # PEP 758 tuple catch (3.14+), normalized by ruff.
    except ValueError, IndexError:
        return None


class StreamProbe(Enum):
    """What a pre-playback probe learned about a stream URL. UNCONFIRMED must
    stay distinct: as DEAD it fails songs over a blocked probe, as PLAYABLE the
    URL is cached unverified and one unreachable CDN edge takes a song out for
    the full TTL."""

    PLAYABLE = "playable"
    DEAD = "dead"
    UNCONFIRMED = "unconfirmed"


# Consecutive UNCONFIRMED verdicts, process-wide; any completed probe resets it.
_unconfirmed_streak = 0


def probe_path_looks_broken() -> bool:
    """True once enough probes in a row failed to complete that the probe, not
    the URLs, is in doubt; callers then stop acting on UNCONFIRMED."""
    return _unconfirmed_streak >= _UNCONFIRMED_STREAK_LIMIT


def _record_probe_outcome(probe: StreamProbe) -> StreamProbe:
    global _unconfirmed_streak
    if probe is StreamProbe.UNCONFIRMED:
        _unconfirmed_streak += 1
        if _unconfirmed_streak == _UNCONFIRMED_STREAK_LIMIT:
            log.warning(
                f"{_unconfirmed_streak} stream probes in a row did not complete — "
                "treating the probe path as unhealthy and trusting cached URLs until "
                "one succeeds"
            )
    else:
        _unconfirmed_streak = 0
    return probe


# One session for every stream probe; the probe closes each connection, so this
# saves connector and SSL-context construction, not a handshake.
# See docs/ARCHITECTURE.md#stream-probe-session
_probe_session: Optional[aiohttp.ClientSession] = None
# One-shot: the playback loop outlives close_probe_session() by up to the 30s
# span flush, and a rebuild from there would strand a session nothing closes.
_probe_session_closed = False


class ProbeSessionClosed(RuntimeError):
    """Raised when a probe is attempted after the session is closed for good."""


def _get_probe_session() -> aiohttp.ClientSession:
    """The process's probe session, created on first use so it binds to the
    running loop. DummyCookieJar is required: `-play <any url>` reaches this
    session, so a real jar lets one guild set a `Domain=com` cookie that is
    replayed to googlevideo for every guild until restart. Rebuilt if closed
    from outside, never after close_probe_session()."""
    global _probe_session
    if _probe_session_closed:
        raise ProbeSessionClosed("stream-probe session is closed")
    if _probe_session is None or _probe_session.closed:
        _probe_session = aiohttp.ClientSession(
            # limit=0: the default 100 would queue the 101st probe against its
            # own 2s budget and report a healthy URL as UNCONFIRMED. Guarded: a
            # media URL, or a redirect it answers with, may name any address.
            # See docs/ARCHITECTURE.md#fetch-host-policy.
            connector=hostguard.GuardedConnector(limit=0),
            # A backstop only: every probe passes its own timeout, which replaces
            # this one. Without one, a request passing none waits aiohttp's 300s.
            timeout=aiohttp.ClientTimeout(total=config.STREAM_PROBE_TIMEOUT_MAX_SECS),
            cookie_jar=aiohttp.DummyCookieJar(),
            # The Location header is parsed as URL(loc, encoded=not this): a redirect
            # gets the same pre-encoded treatment _probe_target gives the first hop.
            requote_redirect_url=False,
        )
    return _probe_session


async def close_probe_session() -> None:
    """Release the probe session for good (MusicBotApp.close()); safe to call
    twice. Errors propagate — the call site guards this step."""
    global _probe_session, _probe_session_closed
    _probe_session_closed = True
    session, _probe_session = _probe_session, None
    if session is not None and not session.closed:
        await session.close()


async def _probe_stream_url(stream_url: str) -> StreamProbe:
    """What YouTube will do with this URL right now. A revoked URL makes ffmpeg
    403 and exit, which discord.py cannot tell from a song that ended, so probe
    with a plain GET, no Range (a revoked URL still answers 206 to a ranged GET,
    and googlevideo rejects HEAD). The body is never read. A probe that never
    completed is UNCONFIRMED, not DEAD.

    For a song with a start offset this is stricter than ffmpeg's own open, which
    is a range request (see yt_stream's seek): a URL that serves a full GET serves
    a ranged one.

    The URL goes in pre-encoded: yarl requotes a plain string, which decodes the
    %3D/%3B inside an HLS manifest's SIGNED path and earns a 403 on a URL ffmpeg
    plays. yt-dlp emits these fully encoded.

    A URL that is not http(s), or that the session's host guard refuses, is DEAD:
    the ladder walks past it and ffmpeg never opens it.
    See docs/ARCHITECTURE.md#fetch-host-policy."""
    if config.url_endpoint(stream_url) is None:
        return StreamProbe.DEAD
    try:
        session = _get_probe_session()
        # read_bufsize=0 + close(), not release(): only the status line matters,
        # and aiohttp otherwise buffers audio from the moment headers land.
        # Per request, read at the call: a bot-setting change reaches the next probe.
        timeout = aiohttp.ClientTimeout(total=config.stream_probe_timeout_secs())
        async with session.get(
            _probe_target(stream_url), read_bufsize=0, timeout=timeout
        ) as response:
            # Only a definite client-side refusal is DEAD: 429 and 5xx say "not
            # right now", as a timeout does, and ffmpeg's -reconnect would very
            # likely have played the song.
            status = response.status
            response.close()
            if status < 400:
                return _record_probe_outcome(StreamProbe.PLAYABLE)
            if status == 429 or status >= 500:
                log.warning(
                    f"stream URL probe got HTTP {status}, treating as "
                    "unconfirmed rather than revoked"
                )
                return _record_probe_outcome(StreamProbe.UNCONFIRMED)
            return _record_probe_outcome(StreamProbe.DEAD)
    except ProbeSessionClosed:
        # Shutdown: the loop can reach here while close() waits on the flush.
        return _record_probe_outcome(StreamProbe.UNCONFIRMED)
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
        # Refused by the host guard, or a host aiohttp will not read (a legacy
        # numeric form such as 127.1, which ffmpeg's resolver would accept): a
        # verdict on the URL, not on the probe path, so the streak is untouched.
        if isinstance(e, aiohttp.InvalidURL) or hostguard.refused_by_guard(e):
            log.warning(f"refusing a media URL: {e}")
            trace.get_current_span().set_attribute("ytdl.unsafe_host", True)
            return StreamProbe.DEAD
        # The fact only — the three call sites each log their own policy.
        log.warning(f"stream URL probe did not complete: {e}")
        return _record_probe_outcome(StreamProbe.UNCONFIRMED)
    except Exception as e:
        # A bug in this function, not evidence about the URL: still UNCONFIRMED
        # (no probe defect may cost a song), but ERROR so a dead session does not
        # read as a flaky CDN forever.
        log.error(
            f"stream URL probe failed unexpectedly: {type(e).__name__}: {e}",
            exc_info=True,
        )
        return _record_probe_outcome(StreamProbe.UNCONFIRMED)


async def _entry_ttl(redis: Optional[aioredis.Redis], cache_key: str) -> Optional[int]:
    """Seconds left on a cache entry, or None when that cannot be established. The
    caller reads None as "no ceiling", so every uncertain answer maps to None rather
    than to a number that would shorten a legitimate write."""
    if redis is None:
        return None
    try:
        ttl = await redis.ttl(cache_key)
    except Exception as e:
        log.warning(f"could not read TTL for {cache_key}: {e}")
        return None
    return ttl if isinstance(ttl, int) and ttl > 0 else None


async def _cache_stream(
    redis: Optional[aioredis.Redis],
    cache_key: str,
    data: YTDLVideoInfo,
    *,
    max_ttl: Optional[int] = None,
    probed: bool = False,
) -> bool:
    """Persist a probed stream URL. True when an entry was written, False when the URL
    isn't worth caching (no usable expiry). `max_ttl` caps the lifetime below the URL's
    own: _STREAM_URL_MAX_TTL is measured from now, so re-caching a URL this call did
    not just extract would hand an old extraction a full fresh lifetime. Used by a
    ladder promotion and by a URL that could not be confirmed. `probed` stamps the
    entry as CONFIRMED playable just now, which is what lets a play seconds later
    skip its own probe; an unconfirmed entry must never carry it."""
    # Absent keys are dropped, not written as None: `{"title": None}` would contradict
    # YTDLVideoInfo, which types title as str and treats absent fields as *missing*.
    stripped: dict[str, Any] = {
        k: data[k] for k in _STREAM_CACHE_FIELDS if data.get(k) is not None
    }
    # The extraction that minted the URL; the song that plays it links back.
    # See docs/ARCHITECTURE.md#observability.
    if traceparent := current_traceparent():
        stripped["traceparent"] = traceparent
    if probed:
        stripped["probed_at"] = time.time()
    ttl = _stream_url_ttl(data.get("url", ""))
    if ttl is not None and max_ttl is not None:
        ttl = min(ttl, max_ttl)
    if ttl and ttl > 0:
        await cache_set(redis, cache_key, stripped, ttl)
        return True
    return False


def _probe_is_recent(data: YTDLVideoInfo) -> bool:
    """Whether this cached entry's URL was confirmed playable inside
    _PROBE_REUSE_SECS. Only a PLAYABLE verdict stamps one, so an unconfirmed entry
    reads False and is probed as before. The window is short because the URL is what
    it re-checks — and `produced_audio` still catches a revocation inside it, at the
    cost of one ffmpeg spawn."""
    stamped = data.get("probed_at")
    return stamped is not None and time.time() - stamped < _PROBE_REUSE_SECS


async def _probe_and_cache(
    redis: Optional[aioredis.Redis], cache_key: str, data: YTDLVideoInfo
) -> Optional[StreamProbe]:
    """Success-path post-processing for a fresh stream extraction: record the
    serving format, probe, cache. Answers the probe's verdict, or None for a URL
    not worth caching and so never probed. A DEAD URL is never cached; an
    UNCONFIRMED one for _UNCONFIRMED_STREAM_TTL only."""
    span = trace.get_current_span()
    _record_serving_format(data)
    if _stream_url_ttl(data.get("url", "")) is None:
        # Uncacheable (no usable expiry, e.g. SoundCloud): a probe would spend a
        # network round only for _cache_stream to decline the write.
        return None
    probe = await _probe_stream_url(data.get("url", ""))
    span.set_attribute("ytdl.stream_probe", probe.value)
    if probe is StreamProbe.PLAYABLE:
        await _cache_stream(redis, cache_key, data, probed=True)
    elif probe is StreamProbe.UNCONFIRMED:
        log.warning(
            "could not confirm a freshly extracted stream URL — caching it for "
            f"{_UNCONFIRMED_STREAM_TTL}s only"
        )
        await _cache_stream(redis, cache_key, data, max_ttl=_UNCONFIRMED_STREAM_TTL)
    return probe


# Stream-cache warms in flight, keyed by their cache key. yt_source starts one from
# the extraction it already paid for and does NOT await it — the reply needs identity,
# not a probed URL. Everything that reads the stream cache joins through
# _stream_cache_get, so the warm is shared rather than raced into a second extraction
# of the same URL. See docs/ARCHITECTURE.md#warming-the-stream-cache.
_INFLIGHT_STREAM_WARMS: dict[str, asyncio.Future[Optional[StreamProbe]]] = {}


async def _warm_in_its_own_span(
    redis: Optional[aioredis.Redis], cache_key: str, data: YTDLVideoInfo
) -> Optional[StreamProbe]:
    """_probe_and_cache under a span of its own. The warm outlives the resolve that
    started it, whose span has ended by the time the probe answers, and an ended
    span drops every attribute written to it."""
    with _tracer.start_as_current_span("ytdl.stream_warm"):
        return await _probe_and_cache(redis, cache_key, data)


def _start_stream_warm(
    redis: Optional[aioredis.Redis], cache_key: str, data: YTDLVideoInfo
) -> asyncio.Future[Optional[StreamProbe]]:
    """Probe and cache one stream URL in the background, or return the job already
    doing it. Its key is gone by the time a joiner resumes, so the next miss starts
    a fresh warm rather than joining a settled one — the same ordering _extract_once
    depends on."""
    running = _INFLIGHT_STREAM_WARMS.get(cache_key)
    if running is not None:
        return running
    return start_single_flight(
        _INFLIGHT_STREAM_WARMS,
        cache_key,
        _warm_in_its_own_span(redis, cache_key, data),
        f"stream cache warm failed for {cache_key}",
    )


async def _stream_cache_get(
    redis: Optional[aioredis.Redis], cache_key: str
) -> Optional[YTDLVideoInfo]:
    """Read the stream cache, joining a warm still in flight for this key rather than
    starting a second extraction of the URL it is about to write. Shielded: the warm
    is shared, so one caller's cancellation must not take it from the others."""
    cached = cast(Optional[YTDLVideoInfo], await cache_get(redis, cache_key))
    if cached is not None:
        return cached
    warm = _INFLIGHT_STREAM_WARMS.get(cache_key)
    if warm is None:
        return None
    trace.get_current_span().set_attribute("ytdl.joined_stream_warm", True)
    with contextlib.suppress(Exception):
        await asyncio.shield(warm)
    return cast(Optional[YTDLVideoInfo], await cache_get(redis, cache_key))


async def invalidate_stream_cache(
    redis: Optional[aioredis.Redis], webpage_url: str
) -> bool:
    """Drop a song's cached stream URL so the next play re-extracts. Returns
    whether an entry existed."""
    return await cache_del(redis, _stream_cache_key(webpage_url))


def _enrich_queueobject(qo: QueueObject, data: YTDLVideoMetadata) -> QueueObject:
    """`qo` with the fields unknown at enqueue time (flat playlist entries carry no
    duration/uploader/thumbnail) filled from `data`, or `qo` itself when nothing
    was missing. The caller puts the copy where the item is held."""
    fills: dict[str, Any] = {}
    fetched_duration = data.get("duration")
    if qo.duration is None and fetched_duration is not None:
        fills["duration"] = int(fetched_duration)
    if qo.uploader is None and data.get("uploader") is not None:
        fills["uploader"] = data.get("uploader")
    if qo.thumbnail is None and data.get("thumbnail") is not None:
        fills["thumbnail"] = data.get("thumbnail")
    return replace(qo, **fills) if fills else qo


# The served format's fields: present on a processed entry, never on a flat one. One
# reaching the flat path means the single-flight key stopped separating profiles, and
# its `url` is a CDN address rather than a watch page.
_PROCESSED_ENTRY_MARKERS = ("format_id", "protocol", "acodec")


def _flat_entry_fields(entry: YTDLEntry) -> Optional[SourceIdentity]:
    """The identity a flat search entry yields, or None when the entry cannot stand
    for a plain song — the caller then takes the full path. webpage_url is derived
    from `id` rather than read from `url`, so the flat and full paths agree by
    construction: it is the stream-cache key, what -remove matches, and part of
    play_history's dedup tuple."""
    video_id = entry.get("id")
    if not video_id:
        return None
    if any(entry.get(marker) is not None for marker in _PROCESSED_ENTRY_MARKERS):
        log.warning("Refusing a processed entry on the flat path: %s", video_id)
        return None
    # Every flat entry is `_type: "url"`, playlists and channels included, so the
    # extractor key is what separates a video from a collection. Absent falls through
    # to the guards below.
    if entry.get("ie_key") not in (None, "Youtube"):
        return None
    if entry.get("live_status") in ("is_live", "is_upcoming"):
        return None
    # Falsy, not just None: a zero duration renders a 0:00 card and stands in
    # ytdl:source for an hour.
    raw_duration = entry.get("duration")
    if not raw_duration:
        return None
    # A missing title means the renderer changed shape. Declined rather than filled
    # with the id, which would reach the card, the queue entry and play_history and
    # stay there — _enrich_queueobject does not back-fill titles.
    title = entry.get("title")
    if not title:
        return None
    return SourceIdentity(
        webpage_url=f"https://www.youtube.com/watch?v={video_id}",
        title=title,
        duration=int(raw_duration),
        uploader=entry.get("uploader") or entry.get("channel"),
        thumbnail=entry.get("thumbnail"),
    )


def _queue_object_from_flat_entry(
    entry: YTDLEntry,
    requester: Union[discord.User, discord.Member],
    *,
    query_source: str,
    queued_at: float,
    queue_position: int,
    user_input: Optional[str],
    source_id: str,
    collection_id: str,
    ts: Optional[int] = None,
) -> Optional[QueueObject]:
    """Build a QueueObject from a flat search entry, or None when the entry cannot be
    queued as a plain song."""
    identity = _flat_entry_fields(entry)
    if identity is None:
        return None
    return _queue_object_from_identity(
        identity,
        requester,
        query_source=query_source,
        queued_at=queued_at,
        queue_position=queue_position,
        user_input=user_input,
        source_id=source_id,
        collection_id=collection_id,
        ts=ts,
    )


def _queue_object_from_identity(
    identity: SourceIdentity,
    requester: Union[discord.User, discord.Member],
    *,
    query_source: str,
    queued_at: float,
    queue_position: int,
    user_input: Optional[str],
    source_id: str,
    collection_id: str,
    ts: Optional[int] = None,
) -> QueueObject:
    """The one place a resolved identity becomes a queue entry — shared by the flat
    path, the full path and a source-cache hit, so all three build the same object.

    The ids are keyword-only with NO default, here and in every stamping helper: a
    cache entry is shared across asks, so they can only come from the caller's own
    parse, and a default would let a call site write a plausible empty one."""
    return QueueObject(
        webpage_url=identity.webpage_url,
        title=identity.title,
        requester=requester,
        ts=ts,
        user_input=user_input,
        duration=identity.duration,
        uploader=identity.uploader,
        thumbnail=identity.thumbnail,
        query_source=query_source,
        queued_at=queued_at,
        queue_position=queue_position,
        source_id=source_id,
        collection_id=collection_id,
    )


_INFLIGHT_EXTRACTS: dict[str, asyncio.Future[Optional[YTDLExtractResult]]] = {}

# The bound on enqueue-time stream warms, which are spawned one per song and share
# the pool with the in-band resolves of every OTHER guild's playback loop. Half the
# workers, so one guild's paste burst can never hold all of them.
prefetch_warm_slot = LoopSemaphore(lambda: max(1, ytdlp_pool.max_workers // 2))


def _inflight_key(cache_key: str, profile: str) -> str:
    """Single-flight key: the cache key the lookup missed on, plus the shape of the
    request. Results of different profiles are not interchangeable — a flat entry's
    `url` is the watch page, a processed one's is the CDN stream URL.
    See docs/ARCHITECTURE.md#resolve-mode."""
    return f"{cache_key}|{profile}"


def _held(
    slot: Optional[contextlib.AbstractAsyncContextManager[Any]],
) -> contextlib.AbstractAsyncContextManager[Any]:
    """`slot` as an async context manager, or nothing to hold. A resolve reached
    outside a command (a lazy entry at dequeue, a test) passes None."""
    return slot if slot is not None else contextlib.nullcontext()


async def _gated_extract(
    request: ExtractRequest,
    pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]],
) -> Optional[YTDLExtractResult]:
    """One extraction, holding the requesting guild's pool slot for as long as it
    runs. The wait for the slot belongs to the job rather than to _extract_once, so
    that a queued job is still a registered one and its key still deduplicates."""
    async with _held(pool_slot):
        return await _run_extract(request)


async def _extract_once(
    key: str,
    request: ExtractRequest,
    *,
    pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
) -> Optional[YTDLExtractResult]:
    """One extraction per distinct query at a time, process-wide: N users pasting the
    same link are N identical jobs against a four-worker pool, racing to write one
    cache entry. The first caller starts the job and the rest await its outcome,
    exception included. Every caller reaches it through shield, the leader included:
    the key carries no guild, so one guild's cancellation must not reach another's.

    `pool_slot` is the guild's bound on workers held at once, and it is taken HERE
    rather than around the caller's whole resolve: a cache hit and a joined job hold
    no worker, and queueing those behind two extractions is what the bound is meant
    to prevent, not to cause. See docs/ARCHITECTURE.md#where-the-resolve-bound-is-taken."""
    while True:
        running = _INFLIGHT_EXTRACTS.get(key)
        if running is not None:
            # A joiner holds no worker of its own — the leader's job is running.
            trace.get_current_span().set_attribute("ytdl.extract_shared", True)
            try:
                return await asyncio.shield(running)
            except PoolSlotUnavailable:
                # The leader's slot budget belongs to ITS caller; this one holds
                # no worker and may have supplied no slot at all. Going round
                # leads. Retire the job here: the done callback runs through
                # call_soon, and a caller joining an already-failed job never
                # suspends, so it reads the same job back and spins.
                if _INFLIGHT_EXTRACTS.get(key) is running:
                    del _INFLIGHT_EXTRACTS[key]
                trace.get_current_span().set_attribute("ytdl.extract_shared", False)
                continue
        # The slot is taken INSIDE the job, so nothing is awaited between the read
        # above and the write below. Awaiting the slot here instead loses the single
        # flight exactly when it is worth most: with the semaphore full, every caller
        # for one key reads an empty registry, queues, and starts a job of its own.
        job = asyncio.ensure_future(_gated_extract(request, pool_slot))
        _INFLIGHT_EXTRACTS[key] = job
        # Registered before the shield, so it runs first: the key is gone before any
        # awaiter resumes, and a re-extraction starts a fresh job.
        job.add_done_callback(lambda _f: _INFLIGHT_EXTRACTS.pop(key, None))
        return await asyncio.shield(job)


async def _extract_for_source(
    key: str,
    request: ExtractRequest,
    search: str,
    *,
    pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
) -> Optional[YTDLExtractResult]:
    """yt_source's extraction, shared by its two request profiles so that an input
    yt-dlp refuses fails identically whichever one asked."""
    try:
        return await _extract_once(key, request, pool_slot=pool_slot)
    except ExtractionError as e:
        # parse_url whitelists no domains, so any dotted host lands here for yt-dlp
        # to accept or reject. An unrecognised site arrives flattened as `unsupported`
        # (UnsupportedError cannot cross the process boundary).
        if e.unsupported:
            trace.get_current_span().set_attribute("ytdl.unsupported_url", True)
            raise Exception(
                f"This link isn't from a site I can play: {search}. Try a "
                "YouTube, Spotify, or SoundCloud link, another yt-dlp-supported "
                "site, or just search by name."
            ) from e
        raise


class _NothingFound(Exception):
    """One search term resolved to nothing: yt-dlp answered with no result, or with
    a result holding no playable entry. Private to yt_source's term ladder, which
    either falls through to the next term or re-raises `public` — the failure every
    caller has always seen — for the last one."""

    def __init__(self, public: Exception) -> None:
        super().__init__(str(public))
        self.public = public


def _nothing_playable(search: str) -> _NothingFound:
    """The miss for a term whose result holds no playable entry."""
    log.warning(f"no playable result for {search!r}")
    return _NothingFound(
        ExtractionError("Couldn't find anything playable for that.", expected=True)
    )


def _age_restricted_miss(error: ExtractionError) -> _NothingFound:
    """The miss for a search term whose result is a video only a signed-in, adult
    account may play. Worded here because yt-dlp's text is cookie advice."""
    log.warning(f"age-restricted result for a search: {error.video_id}")
    return _NothingFound(
        ExtractionError(
            "That search's top result is age-restricted, and I couldn't find "
            "another upload of it.",
            expected=True,
            video_id=error.video_id,
            age_restricted=True,
        )
    )


_SEARCH_KIND_ISRC: Final[str] = "isrc"
_SEARCH_KIND_TITLE: Final[str] = "title"
_SEARCH_KIND_TITLE_MATCHED: Final[str] = "title_matched"
_SEARCH_KIND_MUSIC: Final[str] = "music"

# A YouTube video id. Music search answers with album (`MPREb_…`) and channel
# (`UC…`) ids beside the tracks, and length is what separates them.
_VIDEO_ID_LEN: Final[int] = 11

# Shortest word that can carry a match. Three for Latin letters and digits,
# because "xvi" is a real ask and a two-letter word ("u2") is shared by too much
# to mean anything; two in any other script, where a syllable or a letter carries
# more ("좋은", "до").
_MIN_MATCH_WORD: Final[int] = 3
_MIN_MATCH_WORD_OTHER: Final[int] = 2
# Words that carry no identity, so sharing one is no evidence: a stranger's title
# matched "song", "the" or "you" in a nonsense query. Kept out of both sides.
_MATCH_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "the", "and", "you", "your", "for", "with", "from", "that", "this", "are",
        "not", "does", "was", "but", "all", "out", "now", "into", "about", "what",
        "song", "songs", "track", "music", "official", "video", "audio", "lyrics",
        "lyric", "feat", "version", "full", "hd", "new",
    }
)  # fmt: skip
# Renditions of a song that are not the song. Music search can rank one first —
# measured, a karaoke upload ahead of the original — so a title carrying one is
# passed over unless the ask names it too.
_MATCH_VARIANT_WORDS: Final[frozenset[str]] = frozenset(
    {
        "karaoke", "nightcore", "instrumental", "cover", "remix", "slowed", "sped",
        "reverb", "8d", "live", "acapella", "acoustic", "piano", "tutorial", "reaction",
        "reacts",
    }
)  # fmt: skip
# How far a candidate may run from the length the ask already knows (Spotify's)
# and still be that recording. A judgment, not a measurement: re-encodes and
# re-uploads land within seconds, and an edit or extended cut lands well outside.
_MUSIC_DURATION_TOLERANCE_SECS: Final[int] = 10

# How many results a length gets to choose between. One search POST costs the same
# for one result as for five (0.51 s either way), but a PROCESSED search extracts
# every entry it answers with — 3.69 s for three against 1.22 s for the one this
# would replace, and three times the player requests. So the widening rides the
# flat path only, and the processed path keeps the single result it always had.
_DURATION_MATCH_RESULTS: Final[int] = 3
_SEARCH_PREFIX_RE = re.compile(r"^ytsearch\d*:")


def _search_terms(
    search: str,
    *,
    isrc: Optional[str],
    expected_duration: Optional[int],
    flat: bool,
) -> list[tuple[str, str]]:
    """The terms one ask resolves through, in order, each with the kind it is.

    An ISRC leads when the ask has one. YouTube indexes it on the label's
    art-track upload, which is the album recording, where the title of a
    well-known song finds the music video — 234 s against 263 s for "Shape of
    You", the second carrying a film intro before the music. It can also find
    nothing at all (no art track, nothing indexed), which is what the title term
    behind it is for. A search whose length is known is widened so that
    select_search_entry has something to choose between.
    """
    terms: list[tuple[str, str]] = []
    if isrc is not None:
        # Quoted: unquoted, YouTube reads the code as loose tokens and answers
        # with whatever shares them.
        terms.append((_SEARCH_KIND_ISRC, f'ytsearch:"{isrc}"'))
    if flat and expected_duration is not None and not is_link(search.strip()):
        widened = _SEARCH_PREFIX_RE.sub("", search)
        terms.append(
            (
                _SEARCH_KIND_TITLE_MATCHED,
                f"ytsearch{_DURATION_MATCH_RESULTS}:{widened}",
            )
        )
    else:
        terms.append((_SEARCH_KIND_TITLE, search))
    return terms


def _search_answered_with_nothing(data: YTDLExtractResult) -> bool:
    """A search that found no results at all, as against one whose results are
    unusable — the second is worth a second look at, the first is not. Only a list
    is read: the pick below walks the same entries, and a generator would come back
    empty from having been counted here."""
    entries = data.get("entries")
    return isinstance(entries, list) and not entries


def _dense_script(char: str) -> bool:
    """Whether `char` belongs to a script written without spaces between words
    (Han, kana, Thai, Lao, Khmer, Myanmar), where a run of it is a phrase."""
    point = ord(char)
    return (
        0x3040 <= point <= 0x30FF  # hiragana, katakana
        or 0x31F0 <= point <= 0x31FF  # katakana phonetic extensions
        or 0x3400 <= point <= 0x4DBF  # CJK extension A
        or 0x4E00 <= point <= 0x9FFF  # CJK unified ideographs
        or 0xF900 <= point <= 0xFAFF  # CJK compatibility ideographs
        or 0x20000 <= point <= 0x3FFFF  # CJK extensions B onward
        or 0x0E00 <= point <= 0x0EFF  # Thai, Lao
        or 0x1000 <= point <= 0x109F  # Myanmar
        or 0x1780 <= point <= 0x17FF  # Khmer
    )


def _match_tokens(text: str) -> set[str]:
    """`text` as the tokens a match is counted in: NFKC-normalised and case-folded,
    split at anything that is not a letter, mark or digit. A run of a dense script
    becomes its character pairs, so "夜に駆ける" can share "駆け" with a title. Too
    short or a stopword drops out. See docs/ARCHITECTURE.md#the-relevance-gate."""
    tokens: set[str] = set()
    folded = unicodedata.normalize("NFKC", text).casefold()
    for word in _words(folded):
        for dense, run in _script_runs(word):
            if dense:
                if len(run) == 1:
                    tokens.add(run)
                tokens.update(run[i : i + 2] for i in range(len(run) - 1))
                continue
            floor = (
                _MIN_MATCH_WORD
                if all(ord(char) < 0x250 for char in run)
                else _MIN_MATCH_WORD_OTHER
            )
            if len(run) >= floor and run not in _MATCH_STOPWORDS:
                tokens.add(run)
    return tokens


def _words(text: str) -> Iterator[str]:
    """The runs of letters, combining marks and digits in `text`. By Unicode
    category rather than the regex word class, which ends a Devanagari word at its
    first combining vowel sign."""
    word: list[str] = []
    for char in text:
        if unicodedata.category(char)[0] in "LMN":
            word.append(char)
        elif word:
            yield "".join(word)
            word = []
    if word:
        yield "".join(word)


def _script_runs(word: str) -> Iterator[tuple[bool, str]]:
    """`word` cut where it moves between a dense script and any other."""
    start = 0
    for index in range(1, len(word) + 1):
        if index == len(word) or _dense_script(word[index]) != _dense_script(
            word[start]
        ):
            yield _dense_script(word[start]), word[start:index]
            start = index


def _token_scripts(tokens: set[str]) -> set[str]:
    """The scripts `tokens` are written in, by the first word of each letter's
    Unicode name (LATIN, CYRILLIC, CJK…), kana and Han as one. Digits carry none."""
    scripts: set[str] = set()
    for token in tokens:
        for char in token:
            if not char.isalpha():
                continue
            script = unicodedata.name(char, "").split(" ")[0]
            scripts.add("CJK" if script in ("HIRAGANA", "KATAKANA") else script)
    return scripts


def _music_candidate_matches(
    query: str,
    title: Optional[str],
    artists: str = "",
    *,
    ask_artists: frozenset[str] = frozenset(),
    corroborated: bool = False,
) -> bool:
    """Whether a music-search result is plausibly the answer to `query`.

    `ask_artists` are the ask's words that name an artist somewhere in the result
    set; the candidate has to be credited to one of them, so another act's
    rendition, or an upload that only names the artist in its title, fails.
    The ask's other words are the song, and the title has to carry all of them when
    no artist was named, two thirds when one was, half when the candidate is also
    `corroborated` (music search's top card, by the card's artist, or its length is
    the one the ask knows). An ask naming no artist needs the corroboration: words
    alone match any song that shares a title with a tutorial or a meme. A corroborated candidate by the ask's artist whose title is in a script
    the ask did not type passes on that alone. A rendition (karaoke, live) passes
    only when the ask names it too. See docs/ARCHITECTURE.md#the-relevance-gate."""
    wanted = _match_tokens(_SEARCH_PREFIX_RE.sub("", query))
    if not wanted or not title:
        return False
    title_tokens = _match_tokens(title)
    if (title_tokens & _MATCH_VARIANT_WORDS) != (wanted & _MATCH_VARIANT_WORDS):
        return False
    artist_tokens = _match_tokens(artists)
    named = wanted & ask_artists
    if named and not named & artist_tokens:
        return False
    song_words = wanted - named
    if not song_words:
        return False
    if named and corroborated and named <= artist_tokens:
        scripts = _token_scripts(title_tokens)
        if scripts and not scripts & _token_scripts(song_words):
            return True
    shared = len(song_words & title_tokens)
    if not named:
        return corroborated and shared == len(song_words)
    if corroborated:
        return shared > 0 and 2 * shared >= len(song_words)
    return shared > 0 and 3 * shared >= 2 * len(song_words)


def _music_duration_fits(duration: Optional[int], expected: Optional[int]) -> bool:
    """Whether a resolved candidate's length is the recording the ask knows. Music
    search's flat entries carry no duration, so this is read after the resolve."""
    if expected is None or duration is None:
        return True
    return abs(int(duration) - expected) <= _MUSIC_DURATION_TOLERANCE_SECS


# Where one credited artist ends and the next begins in an artist segment
# ("akiaura, LONOWN & DJ Pointless", "Pritam feat. Arijit Singh").
_CREDIT_SPLIT_RE = re.compile(r",|&|/|\bfeat\.?|\bft\.|\s+x\s+", re.IGNORECASE)


def _music_pick(
    query: str,
    entries: list[Optional[YTDLEntry]],
    *,
    exclude: frozenset[str] = frozenset(),
    expected_duration: Optional[int] = None,
) -> Optional[YTDLEntry]:
    """The first result, top-result card first, that passes the relevance gate and
    whose length (when music search gave one) fits `expected_duration`. `exclude`
    names videos already known not to play."""
    tracks = [
        entry
        for entry in entries
        # Album and channel pages arrive as `YoutubeTab` entries with `MPREb_`/`UC`
        # ids; select_search_entry cannot tell them apart, and queued they play
        # nothing.
        if entry
        and entry.get("ie_key") == "Youtube"
        and len(str(entry.get("id") or "")) == _VIDEO_ID_LEN
        and entry.get("id") not in exclude
    ]
    # The ask names an artist when it carries the whole name of one the answer
    # credits; its words are then artist words, and a candidate by someone else is a
    # rendition. Whole names, so "tie" in a credit does not make "how to tie a tie"
    # an artist's ask. See the gate's docstring.
    asked = _match_tokens(query)
    named: set[str] = set()
    for entry in tracks:
        for credit in _CREDIT_SPLIT_RE.split(entry.get("artists") or ""):
            tokens = _match_tokens(credit)
            if tokens and tokens <= asked:
                named |= tokens
    # The artist music search's own top card credits — read before `exclude`, since
    # a card that cannot play still says whose song the ask is.
    card = next((e for e in entries if e and e.get("music_top")), None)
    card_artists = _match_tokens(card.get("artists") or "") if card else set()
    for entry in tracks:
        duration = entry.get("duration")
        if duration is not None and not _music_duration_fits(
            int(duration), expected_duration
        ):
            continue
        timed = duration is not None and expected_duration is not None
        artists = entry.get("artists") or ""
        if _music_candidate_matches(
            query,
            entry.get("title"),
            artists,
            ask_artists=frozenset(named),
            corroborated=bool(entry.get("music_top"))
            or timed
            or bool(card_artists & _match_tokens(artists)),
        ):
            return entry
    return None


async def _ytmusic_candidate_url(
    search: str,
    *,
    pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
    exclude: frozenset[str] = frozenset(),
    expected_duration: Optional[int] = None,
) -> Optional[str]:
    """The watch URL of what music.youtube.com answers `search` with, chosen by
    _music_pick, or None. One search POST, parsed in the worker: no result is
    extracted, so an age-restricted track in the set cannot fail the search.
    See docs/ARCHITECTURE.md#the-music-search-fallback."""
    query = _SEARCH_PREFIX_RE.sub("", search).strip()
    if not query:
        return None
    url = "https://music.youtube.com/search?q=" + quote_plus(query)
    data = await _extract_for_source(
        _inflight_key(_source_cache_key(url), "music"),
        ExtractRequest(url=url, opts=_YTDL_FLAT_SEARCH_OPTS, music_search=True),
        url,
        pool_slot=pool_slot,
    )
    picked = _music_pick(
        query,
        (data or {}).get("entries") or [],
        exclude=exclude,
        expected_duration=expected_duration,
    )
    span = trace.get_current_span()
    if picked is None:
        span.set_attribute("ytdl.music_no_match", True)
        return None
    span.set_attribute("ytdl.music_pick_top", bool(picked.get("music_top")))
    span.set_attribute("ytdl.music_pick_type", picked.get("music_video_type") or "")
    return f"https://www.youtube.com/watch?v={picked.get('id')}"


async def _cache_music_answer(
    redis: Optional[aioredis.Redis], term: str, found: QueueObject
) -> None:
    """Cache what music search found under the term the next ask reads first, or
    every repeat re-asks the failing search and music search before reaching the
    watch URL's own entry. Marked, so a revalidation does not swap it back."""
    if redis is None:
        return
    await cache_set(
        redis,
        _source_cache_key(term),
        _source_cache_value(
            SourceIdentity(
                webpage_url=found.webpage_url,
                title=found.title,
                duration=found.duration,
                uploader=found.uploader,
                thumbnail=found.thumbnail,
            ),
            via_music=True,
        ),
        _YT_SOURCE_TTL,
    )


def _typed_search(user_input: Optional[str]) -> Optional[SearchAsk]:
    """The search a typed `-play <words>` resolved through, rebuilt from what was
    typed, or None for a link, a Spotify page or nothing."""
    try:
        source = parse_input(user_input) if user_input else None
    except Exception:
        # A link parse_input refuses (an unsupported Spotify page) was never a
        # typed search, and the rescue runs inside its caller's error handling.
        return None
    if not isinstance(source, YTSource) or source.ytsearch is None:
        return None
    return SearchAsk(term=source.ytsearch)


def _video_id_of(webpage_url: str) -> str:
    """The `v=` of a watch URL, or "" for any other shape."""
    return (parse_qs(urlparse(webpage_url).query).get("v") or [""])[0]


def _first_video_entry(
    data: YTDLExtractResult, *, expected_duration: Optional[int] = None
) -> Optional[YTDLEntry]:
    """A wrapper carries the video in `entries`; a lone-video result already is the
    entry. None for a wrapper holding no video: its own webpage_url is the search
    string, and cached as a song it would fail every play for the entry's TTL."""
    if "entries" not in data:
        return data
    # TODO: Validate search results have a usable audio format before accepting.
    # select_search_entry prefers an entry carrying a URL, but nothing checks
    # for an https audio URL at a usable bitrate, so a format-less or
    # low-quality entry is accepted when nothing better exists and only blows
    # up at stream time, looking unrelated.
    return select_search_entry(data["entries"], expected_duration=expected_duration)


@dataclass(frozen=True, slots=True, kw_only=True)
class YoutubePlaylist:
    """What yt_playlist resolves: the tracks to queue, plus the playlist's own title
    (None when the extraction carries none) and how many of its entries were dropped
    as unavailable. A Mix's dropped repeats are not counted as unavailable."""

    title: Optional[str]
    tracks: list[QueueObject]
    unavailable: int


def _playlist_tracks(
    data: YTDLExtractResult, url: str
) -> tuple[list[SourceIdentity], int]:
    """The playable entries of a flat playlist extraction, in order, and how many
    entries were unavailable. Those are dropped HERE, before the cache, so a hit
    cannot resurrect a deleted video the miss already refused."""
    # Optional in the element type, not re-annotated on the loop target: yt-dlp can
    # emit a null entry, which is what the guard below skips — declaring it
    # non-optional excluded that case.
    entries: list[Optional[YTDLEntry]] = data.get("entries") or []
    tracks: list[SourceIdentity] = []
    # A Mix keeps each video's first occurrence: yt-dlp's window walk can repeat a
    # video. A playlist may repeat one on purpose, so it keeps every entry and only
    # the count is recorded. See docs/ARCHITECTURE.md#the-playlist-cache.
    mix = is_mix(data.get("id", ""))
    seen: set[str] = set()
    repeats = 0
    unavailable = 0
    for i, entry in enumerate(entries):
        if not entry:
            unavailable += 1
            log.warning("Skipping null entry at playlist index %d for %s", i, url)
            continue
        video_id = entry.get("id")
        if not video_id:
            unavailable += 1
            log.warning(
                "Skipping entry at playlist index %d (title=%r) — missing video ID for %s",
                i,
                entry.get("title"),
                url,
            )
            continue
        if video_id in seen:
            repeats += 1
            if mix:
                continue
        seen.add(video_id)
        # A private or deleted video arrives as its id alone, with no title and no
        # duration; a live entry has a title and is kept. Checked after the repeat,
        # so a Mix that walks past one unavailable video twice counts it once.
        if not entry.get("title") and entry.get("duration") is None:
            unavailable += 1
            log.warning(
                "Skipping unavailable video %s at playlist index %d for %s",
                video_id,
                i,
                url,
            )
            continue
        # A flat entry already carries what the card shows. duration is None on a
        # live entry; uploader falls back to channel on lockupViewModel entries.
        raw_duration = entry.get("duration")
        tracks.append(
            SourceIdentity(
                # Derived from `id`, never read from `url`: that is /shorts/{id} for a
                # Short, a second stream-cache key and a second play_history row for
                # one video.
                webpage_url=f"https://www.youtube.com/watch?v={video_id}",
                title=entry.get("title") or video_id,
                duration=int(raw_duration) if raw_duration is not None else None,
                uploader=entry.get("uploader") or entry.get("channel"),
                thumbnail=entry.get("thumbnail"),
            )
        )
    if unavailable:
        trace.get_current_span().set_attribute("ytdl.playlist_unavailable", unavailable)
    if repeats:
        span = trace.get_current_span()
        span.set_attribute("ytdl.playlist_repeats", repeats)
        span.set_attribute("ytdl.playlist_repeats_dropped", mix)
        if mix:
            log.info("Dropped %d repeated entries from the mix at %s", repeats, url)
    return tracks, unavailable


async def _revalidate_source(
    redis: Optional[aioredis.Redis],
    cache_key: str,
    search: str,
    *,
    expected_duration: Optional[int] = None,
) -> None:
    """Refresh a stale source entry behind the reply that was served from it.

    Searches only: what goes stale is the query → video mapping YouTube's ranking
    decides, and a link's mapping is the link. One flat POST, so the refresh costs a
    fraction of the resolve it saves the next play. Nothing here may raise into the
    task — the entry it failed to refresh is still the one being served.

    `expected_duration` is the one its resolve used, so the refresh re-picks under the
    same rule and a length-matched term keeps the recording it chose. The write
    re-stamps the entry, so a term played daily never ages out of this path."""
    try:
        data = await _extract_once(
            _inflight_key(cache_key, "flat"),
            ExtractRequest(url=search, opts=_YTDL_FLAT_SEARCH_OPTS),
        )
        entry = (
            _first_video_entry(data, expected_duration=expected_duration)
            if data is not None
            else None
        )
        identity = _flat_entry_fields(entry) if entry is not None else None
        if identity is None:
            # A live result, one without a duration, or none at all. The stale entry
            # outlives this attempt rather than being dropped: it still plays.
            return
        await cache_set(redis, cache_key, _source_cache_value(identity), _YT_SOURCE_TTL)
        log.debug(f"refreshed a stale source cache entry: {cache_key}")
    except Exception as e:
        log.warning(f"source cache revalidation failed for {search!r}: {e!r}")


class YTDL(discord.FFmpegOpusAudio):
    FFMPEG_OPTS = {
        # `-reconnect_on_http_error 5xx` is what answers a mid-song 503; the
        # `-reconnect` beside it covers a truncated stream. Needs an ffmpeg no older
        # than late 2020. See docs/ARCHITECTURE.md#mid-song-reconnects.
        "before_options": " ".join(_RECONNECT_ARGS),
        # discord.py emits `-fec true -packet_loss 15` on every spawn, and libopus
        # answers in-band FEC above 8 % expected loss by leaving CELT for SILK/hybrid
        # on every frame. These trail its arguments, so they win; `-c:a copy` has no
        # encoder to read them. See docs/ARCHITECTURE.md#encoder-mode.
        "options": "-vn -fec false -packet_loss 0",
    }

    def __init__(
        self,
        channel: discord.TextChannel,
        url: str,
        *,
        data: YTDLVideoInfo,
        queued: QueueObject,
        before_options: Optional[str] = None,
        options: Optional[str] = None,
        codec: Optional[str] = None,
        bitrate: Optional[int] = None,
    ) -> None:
        # codec=None keeps discord.py's `-c:a libopus` default; "copy" remuxes.
        # bitrate=None keeps its 128k default; a kbps int raises the encode target
        # for the one source worth it. The copy path reads neither.
        super().__init__(
            url,
            executable="ffmpeg",
            before_options=before_options,
            options=options,
            codec=codec,
            bitrate=bitrate,
        )

        # The ask this source plays, held rather than copied field by field. Every
        # rebuild of a QueueObject from a playing song is replace() off this one,
        # so a field added to the queue entry crosses into playback and back with
        # no keyword here. The properties below are the reads.
        self.queued = queued
        self.channel = channel
        # Seconds skipped via FFmpeg -ss; audio position = start_offset + elapsed.
        self.start_offset: int = queued.ts or 0

        self.data = data
        self.uploader = data.get("uploader")
        self.uploader_url = data.get("uploader_url")
        self.date = data.get("upload_date") or "00000000"
        self.upload_date = self.date[6:8] + "." + self.date[4:6] + "." + self.date[0:4]
        self.title = data.get("title")
        self.thumbnail = data.get("thumbnail")
        self.description = data.get("description")
        # `or 0`, not a dict default: yt-dlp sets "duration" to None (not absent)
        # for livestreams, and int(None) raises.
        self.duration_secs: int = int(data.get("duration") or 0)
        # fmt_duration everywhere, so the embeds and the bar agree on "3:30". A
        # label, named apart from the item's `duration`, which is the seconds.
        self.duration_label = fmt_duration(self.duration_secs)
        self.tags = data.get("tags")
        self.webpage_url = data.get("webpage_url")
        self.views = data.get("view_count")
        self.likes = data.get("like_count")
        self.dislikes = data.get("dislike_count")
        self.url = data.get("url")
        self.abr = data.get("abr")
        self.asr = data.get("asr")
        self.acodec = data.get("acodec")

        self._frames_read: int = 0
        self._packets_read: int = 0

    # ── the ask, read off the queue object this source was built from ──
    # Aliases, so a playing song's ask is spelled the way a queued item's is.
    # Read-only because the item they read is frozen. played_at below is the one
    # field the loop writes, and it writes it by replacing the item held here.

    @property
    def requester(self) -> Union[discord.User, discord.Member]:
        return self.queued.requester

    @property
    def user_input(self) -> Optional[str]:
        return self.queued.user_input

    @property
    def persisted(self) -> bool:
        return self.queued.persisted

    @property
    def interjected(self) -> bool:
        return self.queued.interjected

    @property
    def is_resume(self) -> bool:
        return self.queued.is_resume

    @property
    def start_paused(self) -> bool:
        return self.queued.start_paused

    @property
    def is_restart(self) -> bool:
        return self.queued.is_restart

    @property
    def stream_attempts(self) -> int:
        return self.queued.stream_attempts

    @property
    def failed_format_ids(self) -> frozenset[str]:
        return self.queued.failed_format_ids

    @property
    def queued_at(self) -> float:
        return self.queued.queued_at

    @property
    def queue_position(self) -> int:
        return self.queued.queue_position

    @property
    def query_source(self) -> str:
        return self.queued.query_source

    @property
    def np_card(self) -> Optional[NpCard]:
        return self.queued.np_card

    @property
    def resolved_from(self) -> Optional[SearchAsk]:
        return self.queued.resolved_from

    @property
    def source_id(self) -> str:
        return self.queued.source_id

    @property
    def collection_id(self) -> str:
        return self.queued.collection_id

    @property
    def played_id(self) -> str:
        """What this song plays as, off its own resolved URL — the queue object's
        property reads webpage_url, which is empty until the resolve lands."""
        return played_id_of(self.webpage_url or "")

    @property
    def played_at(self) -> float:
        return self.queued.played_at

    @played_at.setter
    def played_at(self, epoch: float) -> None:
        """The loop's start stamp, the one ask field a playing song writes. The
        source holds the stamped entry from here on; the object it was built from
        is not written, so nothing else holding that object sees the stamp."""
        self.queued = replace(self.queued, played_at=epoch)

    def __getitem__(self, item: str) -> Any:
        return self.__getattribute__(item)

    def read(self) -> bytes:
        """Read the next packet, counting the AUDIO ones for elapsed_secs.

        The first two are never audio — discord.py yields OpusHead and OpusTags like
        any other packet — so counting them both skewed every position surface and
        made produced_audio true for a stream that emitted nothing else.
        """
        data = super().read()
        if data:
            self._packets_read += 1
            if self._packets_read > _OGG_HEADER_PACKETS:
                self._frames_read += 1
        return data

    @property
    def produced_audio(self) -> bool:
        """False when ffmpeg exited without delivering an audio frame: the stream
        never opened (typically a 403 on a revoked URL), or produced only its
        container headers. discord.py hands either to `after` like a finished
        song, so this count is what tells them apart."""
        return self._frames_read > 0

    @property
    def elapsed_secs(self) -> float:
        """Seconds of audio delivered to the player so far. Frozen during any
        pause, because AudioPlayer does not call read() then."""
        return self._frames_read * (discord.opus.Encoder.FRAME_LENGTH / 1000.0)

    @property
    def position_secs(self) -> float:
        """True audio position: the -ss offset plus seconds delivered. The single
        source of truth for every position surface (bar, presence, pause
        confirmation, history)."""
        return self.start_offset + self.elapsed_secs

    @classmethod
    async def prefetch_stream(
        cls,
        qo: QueueObject,
        redis: Optional[aioredis.Redis] = None,
        *,
        confirm: bool = False,
    ) -> Optional[QueueObject]:
        """Populate the stream URL cache for a queued song so yt_stream() is a
        cache hit by the time it plays. No-op with no redis or an already-cached
        URL; errors are logged and swallowed (yt_stream() extracts fresh).

        Returns the item — with duration/uploader/thumbnail back-filled from what
        the cache or the extraction knew, when it lacked them — and None ONLY when
        an extraction was attempted and produced nothing, so an interjection can
        decline a head it cannot prove playable. Anything unprovable — no Redis —
        answers with the item as it came.

        `confirm` is for a caller about to stop what is playing for `qo`: a cached
        URL whose verdict is older than _PROBE_REUSE_SECS is probed now, walking the
        ladder and re-extracting a revoked one, and a PLAYABLE verdict is restamped
        so the play reuses it. None when nothing playable came of that. A miss is
        probed by its extraction either way."""
        warmed, _ = await cls.warm_stream(qo, redis, confirm=confirm)
        return warmed

    @classmethod
    @_tracer.start_as_current_span("ytdl.warm_stream")
    async def warm_stream(
        cls,
        qo: QueueObject,
        redis: Optional[aioredis.Redis] = None,
        *,
        confirm: bool = False,
    ) -> tuple[Optional[QueueObject], Optional[YTDLVideoInfo]]:
        """prefetch_stream, and the stream a loudness scan of the song can read: the
        cached entry, or the fresh extraction unless its probe found the URL dead.
        A source whose URL is never cached — SoundCloud, a direct file — answers
        with its extraction all the same. See
        docs/ARCHITECTURE.md#when-a-song-is-measured."""
        trace.get_current_span().set_attribute("ytdl.url", qo.webpage_url)
        if redis is None:
            trace.get_current_span().set_attribute("ytdl.skipped", True)
            return qo, None
        cache_key = _stream_cache_key(qo.webpage_url)
        cached = await _stream_cache_get(redis, cache_key)
        already_cached = cached is not None
        trace.get_current_span().set_attribute("ytdl.already_cached", already_cached)
        if already_cached:
            if confirm and not _probe_is_recent(cached):
                try:
                    cached = await cls._resolve_playable_stream(qo, redis, stamp=True)
                except Exception as e:
                    trace.get_current_span().record_exception(e)
                    trace.get_current_span().set_status(
                        StatusCode.ERROR, f"confirm failed: {e}"
                    )
                    log.warning(
                        f"could not confirm the stream for {qo.webpage_url}: {e}"
                    )
                    return None, None
            return _enrich_queueobject(qo, cached), cached
        try:
            # Single-video cast: stream opts on a watch URL never yield a
            # search/playlist wrapper. Single-flighted with the playback loop's
            # own resolve of the same song; a joined caller shares the winner's
            # dict, so neither path may mutate it.
            data = cast(
                Optional[YTDLVideoInfo],
                await _extract_once(
                    _inflight_key(cache_key, "stream"),
                    ExtractRequest(url=qo.webpage_url, opts=_YTDL_STREAM_OPTS),
                ),
            )
            trace.get_current_span().set_attribute(
                "ytdl.extract_success", data is not None
            )
        except Exception as e:
            trace.get_current_span().record_exception(e)
            log.warning(f"prefetch_stream failed for {qo.webpage_url}: {e}")
            # The rescue's resolve warms the new song's stream itself, and its play
            # measures it.
            rescued = await cls.rescue_age_restricted(qo, e, redis)
            if rescued is not None:
                return rescued, None
            trace.get_current_span().set_status(
                StatusCode.ERROR, f"prefetch_stream failed: {e}"
            )
            return None, None
        if data is not None:
            # Shielded like every other join: a cancelled prefetch (every bulk queue
            # mutation cancels one) must leave the warm running for whoever else is
            # waiting on this key. The CancelledError still propagates from here.
            probe = await asyncio.shield(_start_stream_warm(redis, cache_key, data))
            stream = None if probe is StreamProbe.DEAD else data
            return _enrich_queueobject(qo, data), stream
        return None, None

    @classmethod
    @_tracer.start_as_current_span("ytdl.prefetch_loudness")
    async def prefetch_loudness(
        cls, qo: QueueObject, stream: YTDLVideoInfo, redis: Optional[aioredis.Redis]
    ) -> None:
        """Measure a queued song before its turn, from the stream its warm resolved,
        so a normalizing guild's play reads the level from Redis instead of waiting
        on the scan. Waits for the whole scan: nobody is listening here.
        See docs/ARCHITECTURE.md#when-a-song-is-measured."""
        trace.get_current_span().set_attribute("ytdl.url", qo.webpage_url)
        if redis is not None:
            await _song_loudness(stream, qo.webpage_url, redis)

    @staticmethod
    def _candidate_ladder(data: YTDLVideoInfo) -> list[AudioCandidate]:
        """The audio URLs to try for this song, best first.

        Rung 0 is always synthesized from the top level, because that IS the selected
        format — `audio_candidates` stores only the alternatives behind it. So "rung 0
        and the URL the probe already validated are the same thing" holds by
        construction rather than by maintenance, and entries cached before the ladder
        existed (or extractors exposing no format list) need no special case: they
        simply have no alternatives."""
        if not data.get("url"):
            return []
        alternatives = data.get("audio_candidates") or []
        return [_candidate_shape(cast(dict[str, Any], data)), *alternatives]

    @classmethod
    async def _probe_candidate_ladder(
        cls, data: YTDLVideoInfo, *, deprioritize: frozenset[str] = frozenset()
    ) -> tuple[StreamProbe, Optional[int]]:
        """Probe the ladder in order and promote the first URL YouTube will actually
        serve onto `data`, returning the verdict and the index it settled on.

        Only DEAD advances a rung. UNCONFIRMED stops the walk where it stands and
        promotes that rung, because every candidate shares one host and one `expire`
        — so a probe that could not complete here will not complete for the next one
        either. Promoting rather than returning the head is what keeps a rung already
        proven DEAD from being served unverified.

        `deprioritize` names formats that failed a previous play. They move to the
        BACK of the walk rather than being removed, so a single-format video still
        has something to try. See docs/ARCHITECTURE.md#stream-retry-ladder.
        """
        ladder = cls._candidate_ladder(data)
        if deprioritize:
            tainted = [c for c in ladder if str(c.get("format_id")) in deprioritize]
            ladder = [
                c for c in ladder if str(c.get("format_id")) not in deprioritize
            ] + tainted
        span = trace.get_current_span()
        span.set_attribute("ytdl.candidates", len(ladder))
        for index, candidate in enumerate(ladder):
            probe = await _probe_stream_url(candidate.get("url", ""))
            if probe is StreamProbe.DEAD:
                continue
            if candidate.get("format_id") != data.get("format_id"):
                log.warning(
                    f"audio format {data.get('format_id')} is not being served for "
                    f"{data.get('webpage_url')} — falling back to "
                    f"{candidate.get('format_id')}"
                )
                # Replace, not merge: _candidate_shape drops keys the format does
                # not carry, so a rung with no `abr`/`asr` would otherwise inherit
                # the dead format's numbers and advertise a bitrate nothing is using.
                # The cast is because the checker cannot see that AudioCandidate's
                # keys are a subset of YTDLVideoInfo's.
                promoted = cast(dict[str, Any], data)
                for stale in _CANDIDATE_FIELDS:
                    promoted.pop(stale, None)
                promoted.update(candidate)
            # Unconditional, NOT `if index:` — `deprioritize` reorders the walk, so
            # a winner can land at index 0 while still differing from the stored head.
            # The winner is rung 0 now, so only what follows it is stored, and the
            # rungs ahead of it rotate to the BACK rather than being deleted: a rung
            # dies for reasons that pass, and demotion lets it recover.
            data["audio_candidates"] = ladder[index + 1 :] + ladder[:index]
            span.set_attribute("ytdl.candidate_index", index)
            return probe, index
        return StreamProbe.DEAD, None

    @classmethod
    async def _resolve_playable_stream(
        cls,
        qo: QueueObject,
        redis: Optional[aioredis.Redis],
        *,
        allow_reextract: bool = True,
        stamp: bool = False,
    ) -> YTDLVideoInfo:
        """Resolve a song to stream data whose URL YouTube will serve. Every URL
        is probed first (a revoked one fails as silence, nothing logged).

        Sideways before in place: one extraction carries the whole audio ladder,
        so a dead URL costs a probe of the next format rather than a re-extraction
        that would re-select the same one. Only when every rung is dead is the
        entry dropped and re-extracted once.

        UNCONFIRMED is not DEAD: the URL still plays and is cached only briefly.
        A cached one is dropped and re-extracted for a freshly signed URL on the
        same edge, which cures an early revocation; that drop is never charged
        against _MAX_STREAM_EXTRACTIONS. Two brakes: once the probe path looks
        broken process-wide the cached URL is served untouched, and
        `allow_reextract=False` (the background prefetch) declines to re-extract.
        `stamp` re-caches a cached URL that probed PLAYABLE with a fresh `probed_at`,
        so a play inside _PROBE_REUSE_SECS reuses this verdict.
        """
        span = trace.get_current_span()
        cache_key = _stream_cache_key(qo.webpage_url)

        data = await _stream_cache_get(redis, cache_key)
        span.set_attribute("ytdl.cache_hit", data is not None)
        # Read BEFORE a promotion rewrites the entry: it is the ceiling a re-cache of
        # a not-freshly-extracted URL must respect (see _cache_stream's max_ttl).
        remaining_ttl = await _entry_ttl(redis, cache_key) if data is not None else None

        extractions = 0
        while True:
            extracted_fresh = False
            if data is None:
                if extractions >= _MAX_STREAM_EXTRACTIONS:
                    break
                # Single-video cast, as in prefetch_stream, and single-flighted with
                # it. _extract_once pops its key first, so this retry gets a fresh job.
                data = cast(
                    Optional[YTDLVideoInfo],
                    await _extract_once(
                        _inflight_key(cache_key, "stream"),
                        ExtractRequest(url=qo.webpage_url, opts=_YTDL_STREAM_OPTS),
                    ),
                )
                extractions += 1
                span.set_attribute("ytdl.extracted_fresh", True)
                if data is None:
                    raise RuntimeError("Could not extract stream data")
                extracted_fresh = True

            if (
                not extracted_fresh
                and _probe_is_recent(data)
                and str(data.get("format_id")) not in qo.failed_format_ids
            ):
                # The resolve probed this URL seconds ago and cached the verdict with
                # it. Re-probing spends a network round trip to re-confirm a signature
                # good for half an hour. A format that already failed a play of this
                # song walks the ladder instead.
                span.set_attribute("ytdl.probe_reused", True)
                _record_serving_format(data)
                return data

            if extracted_fresh:
                # _extract_once hands every joiner the same dict, and the walk
                # below promotes onto the one it is given.
                data = cast(YTDLVideoInfo, dict(data))
            probe, winner = await cls._probe_candidate_ladder(
                data, deprioritize=qo.failed_format_ids
            )
            span.set_attribute("ytdl.stream_probe", probe.value)

            if probe is StreamProbe.PLAYABLE:
                _record_serving_format(data)
                # A promotion rewrites the entry too, else a cached ladder whose head
                # is dead re-probes it every play until the TTL lapses. (winner is
                # never None on PLAYABLE; the comparison is for the type checker.)
                promoted = winner is not None and winner > 0
                if extracted_fresh or promoted or stamp:
                    await _cache_stream(
                        redis,
                        cache_key,
                        data,
                        max_ttl=None if extracted_fresh else remaining_ttl,
                        probed=True,
                    )
                return data

            if probe is StreamProbe.UNCONFIRMED:
                if extracted_fresh:
                    # Nowhere better to go: play it, cache it briefly.
                    _record_serving_format(data)
                    await _cache_stream(
                        redis, cache_key, data, max_ttl=_UNCONFIRMED_STREAM_TTL
                    )
                    return data
                if probe_path_looks_broken() or not allow_reextract:
                    log.warning(
                        f"serving the cached stream URL for {qo.webpage_url} unverified "
                        f"(probe unhealthy={probe_path_looks_broken()}, "
                        f"reextract_allowed={allow_reextract})"
                    )
                    _record_serving_format(data)
                    return data
                log.warning(
                    f"could not confirm the cached stream URL for {qo.webpage_url} "
                    "— dropping it from the cache and re-extracting"
                )
                await cache_del(redis, cache_key)
                data = None
                continue

            if probe is not StreamProbe.DEAD:
                # A fourth enum member must not silently inherit "revoked" below.
                raise AssertionError(f"unhandled stream probe verdict: {probe}")

            if not extracted_fresh:
                # Only a cached URL has an entry to drop.
                log.warning(
                    f"YouTube revoked every cached audio URL for {qo.webpage_url} "
                    "— dropping the entry and re-extracting"
                )
                await cache_del(redis, cache_key)
            elif extractions < _MAX_STREAM_EXTRACTIONS:
                log.warning(
                    f"every freshly extracted audio URL for {qo.webpage_url} probed "
                    "dead — re-extracting with the budget that remains"
                )
            else:
                log.warning(
                    f"every freshly extracted audio URL for {qo.webpage_url} probed "
                    "dead — giving up"
                )
            data = None

        raise RuntimeError(
            f"YouTube refused the audio stream for {qo.webpage_url} even after re-extracting"
        )

    @classmethod
    @_tracer.start_as_current_span("ytdl.yt_stream")
    async def yt_stream(
        cls,
        qo: QueueObject,
        channel: discord.TextChannel,
        *,
        volume: float = 1.0,
        loudness: LoudnessMode = LoudnessMode.OFF,
        channel_bitrate: Optional[int] = None,
        redis: Optional[aioredis.Redis] = None,
        allow_reextract: bool = True,
    ) -> YTDL:
        """Resolve a queued song to a playable YTDL source, from the stream-URL
        cache when present. `allow_reextract=False` keeps an unconfirmable
        cached URL rather than re-extracting: the background prefetch, whose
        cancellation every bulk mutation waits on, must not put an
        uninterruptible executor job in that path."""
        trace.get_current_span().set_attribute("ytdl.url", qo.webpage_url)

        try:
            data = await cls._resolve_playable_stream(
                qo, redis, allow_reextract=allow_reextract
            )
        except ExtractionError as e:
            # The song plays as what music search found for its ask, and the
            # YTDL carries the re-pointed item, so the card and history name it.
            rescued = await cls.rescue_age_restricted(qo, e, redis)
            if rescued is None:
                raise
            qo = rescued
            data = await cls._resolve_playable_stream(
                qo, redis, allow_reextract=allow_reextract
            )

        ffmpeg_opts = cls.FFMPEG_OPTS.copy()
        if qo.ts:
            # Two-pass seek, both halves load-bearing: the input seek makes the HTTP
            # range request, and `-ss 0` on the output drops the pre-roll it lands
            # in. Input-side alone lands 5-10s early; output-side alone downloads
            # from 0:00. See docs/ARCHITECTURE.md#audio-pipeline.
            # No user notice here: prefetch constructs this while the previous
            # song still plays. MusicPlayer's start path announces the offset.
            ffmpeg_opts["before_options"] += f" -ss {qo.ts}"
            ffmpeg_opts["options"] += " -ss 0"
        gain_db: Optional[float] = None
        if loudness is LoudnessMode.NORMALIZE:
            span = trace.get_current_span()
            lufs, measured = await _song_loudness(
                data, qo.webpage_url, redis, wait=config.loudness_scan_timeout_secs()
            )
            if measured is not None:
                # The gain asked for, against what fits under the ceiling. A song
                # with less headroom than gain lands short of the target, because
                # the limiter holds back the difference.
                span.set_attribute(
                    "ytdl.normalize_headroom_db", _PEAK_CEILING_DBFS - measured.peak
                )
            if lufs is not None:
                gain_db = normalize_gain_db(lufs)
                span.set_attribute("ytdl.normalize_gain_db", gain_db)
        # Chain first, codec second: ffmpeg refuses `-c:a copy` alongside any
        # filtergraph, and asking _audio_filters what it produced keeps the two
        # from disagreeing when a filter is added.
        filters = _audio_filters(volume, loudness, gain_db)
        codec = _passthrough_codec(data, filtered=bool(filters))
        if filters:
            ffmpeg_opts["options"] += f" -filter:a {','.join(filters)}"
        # Beside the codec decision, and for the same reason: both describe what
        # the encoder is asked to do, and the copy path reads neither.
        bitrate = _encode_bitrate_kbps(data, channel_bitrate=channel_bitrate)
        if bitrate is not None:
            trace.get_current_span().set_attribute("ytdl.encode_bitrate_kbps", bitrate)

        return cls(
            channel,
            data["url"],
            data=data,
            queued=qo,
            before_options=ffmpeg_opts["before_options"],
            options=ffmpeg_opts["options"],
            codec=codec,
            bitrate=bitrate,
        )

    @classmethod
    @_tracer.start_as_current_span("ytdl.yt_source")
    async def yt_source(
        cls,
        requester: Union[discord.User, discord.Member],
        search: str,
        *,
        query_source: str,
        queued_at: float,
        queue_position: int,
        user_input: Optional[str],
        source_id: str,
        collection_id: str,
        download: bool = False,
        ts: Optional[int] = None,
        redis: Optional[aioredis.Redis] = None,
        flat: bool = False,
        pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
        isrc: Optional[str] = None,
        expected_duration: Optional[int] = None,
    ) -> QueueObject:
        """Resolve a search term or URL to a QueueObject, from the source cache
        when present. flat=True answers a SEARCH from one search POST when the
        first result is a plain video with a duration — no watch page, no player
        call, and no stream URL, which the prefetch fills later; anything else
        takes the full extraction. query_source, queued_at, queue_position and
        user_input are REQUIRED so the QueueObject leaves complete — a default
        would let a call site write a plausible zero — and so are
        `source_id`/`collection_id`, the ids of the PARSE this resolve serves
        (docs/ARCHITECTURE.md#source-identity): they cannot be read off the result,
        and the source cache is shared across asks, so a cache hit must take them
        from this caller. user_input None falls back to `search`, which is what the
        user typed only for a direct -play of one song; for an expanded collection
        `search` is a generated title, not the link -remove matches.

        `isrc` and `expected_duration` are what a Spotify track knows about itself,
        and they decide WHICH term resolves: see _search_terms. Each term caches
        under its own key, so a fallback is spent once per track per TTL; a song
        only music search found is cached under the first term too.
        """
        terms = _search_terms(
            search, isrc=isrc, expected_duration=expected_duration, flat=flat
        )
        resolve_term = partial(
            cls._resolve_term,
            requester,
            expected_duration=expected_duration,
            query_source=query_source,
            queued_at=queued_at,
            queue_position=queue_position,
            user_input=user_input,
            source_id=source_id,
            collection_id=collection_id,
            download=download,
            ts=ts,
            redis=redis,
            pool_slot=pool_slot,
        )
        # A Spotify-shaped ask, whose user_input (a link) cannot rebuild the search:
        # every item it resolves to carries it, for rescue_age_restricted.
        asked = (
            SearchAsk(term=search, isrc=isrc, secs=expected_duration)
            if (isrc is not None or expected_duration is not None)
            and not is_link(search.strip())
            else None
        )

        async def resolve(term: str, **kwargs: Any) -> QueueObject:
            found = await resolve_term(term, **kwargs)
            return found if asked is None else replace(found, resolved_from=asked)

        last_miss: Optional[_NothingFound] = None
        # Videos a term landed on that refused a signed-out client its age check.
        age_gated: set[str] = set()
        for index, (kind, term) in enumerate(terms):
            trace.get_current_span().set_attribute("ytdl.search_kind", kind)
            try:
                found = await resolve(term, flat=flat)
                if kind != _SEARCH_KIND_ISRC or _music_duration_fits(
                    found.duration, expected_duration
                ):
                    return found
                # An ISRC names one recording, so an upload this far from its
                # length is mis-tagged: measured, a 176 s clip for a 268 s track.
                trace.get_current_span().set_attribute(
                    "ytdl.isrc_length_mismatch", True
                )
                log.info(
                    f"ISRC search {term!r} found {found.webpage_url} at "
                    f"{found.duration}s against {expected_duration}s; declined"
                )
                last_miss = _nothing_playable(term)
            except _NothingFound as miss:
                last_miss = miss
            except ExtractionError as e:
                # A link names the one video it plays; a search can be answered
                # by another upload of the same song.
                if not e.age_restricted or is_link(search.strip()):
                    raise
                age_gated.add(e.video_id)
                last_miss = _age_restricted_miss(e)
            if index < len(terms) - 1:
                log.info(
                    f"{kind} search {term!r} found nothing playable; "
                    f"falling back to {terms[index + 1][1]!r}"
                )
        if last_miss is None:
            raise AssertionError("_search_terms never returns an empty ladder")

        # Every ytsearch term missed. For a SEARCH that can mean YouTube withheld
        # the results, or ranked an age-restricted video first; music search is
        # subject to neither. A LINK is excluded: it named one video, and a second
        # opinion on a different corpus would play something the user did not ask for.
        if not is_link(search.strip()):
            span = trace.get_current_span()
            span.set_attribute("ytdl.music_fallback", True)
            span.set_attribute(
                "ytdl.music_fallback_trigger",
                "age_restricted" if age_gated else "nothing_found",
            )
            found = await cls._music_answer(
                search,
                resolve,
                cache_terms=(terms[0][1],),
                user_input=user_input,
                redis=redis,
                pool_slot=pool_slot,
                expected_duration=expected_duration,
                exclude=frozenset(age_gated),
            )
            if found is not None:
                return found

        # Raised as the failure the caller has always seen, chained to the wrapper
        # so the traceback keeps the frame that found nothing.
        raise last_miss.public from last_miss

    @staticmethod
    async def _music_answer(
        search: str,
        resolve: Callable[..., Awaitable[QueueObject]],
        *,
        cache_terms: tuple[str, ...],
        user_input: Optional[str],
        redis: Optional[aioredis.Redis],
        pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]],
        expected_duration: Optional[int],
        exclude: frozenset[str],
    ) -> Optional[QueueObject]:
        """What music search answers `search` with, resolved through `resolve` as a
        link and cached under each of `cache_terms`, or None. Never raises: both legs are
        best-effort, and the ask keeps the answer it earned."""
        try:
            watch_url = await _ytmusic_candidate_url(
                search,
                pool_slot=pool_slot,
                exclude=exclude,
                expected_duration=expected_duration,
            )
            if watch_url is None:
                return None
            log.info(f"search {search!r} missed; music search found {watch_url}")
            # Never flat: the candidate is a link now, and the link path is what
            # fills both caches from one round. The needle is the ask's, not the
            # watch URL's, so -remove still matches what was typed.
            found = await resolve(
                watch_url,
                flat=False,
                user_input=user_input if user_input is not None else search,
            )
            if not _music_duration_fits(found.duration, expected_duration):
                # A Spotify ask knows its length, and the pick ran too far from it
                # to be that recording: declined like any miss.
                trace.get_current_span().set_attribute(
                    "ytdl.music_duration_mismatch", True
                )
                log.info(
                    f"music search's candidate {watch_url} for {search!r} runs "
                    f"{found.duration}s against {expected_duration}s; declined"
                )
                return None
            # Stamped only here: an attempt that declined or failed is
            # `ytdl.music_fallback` alone, still the ladder's kind.
            trace.get_current_span().set_attribute(
                "ytdl.search_kind", _SEARCH_KIND_MUSIC
            )
            for cache_term in cache_terms:
                await _cache_music_answer(redis, cache_term, found)
            return found
        except Exception as e:
            # A candidate raises yt-dlp's cookies boilerplate, which user_message
            # shows verbatim for an `expected` error, and the music ask's
            # unsupported branch names the internal search URL.
            log.warning(f"music fallback for {search!r} failed: {e!r}")
            return None

    @classmethod
    @_tracer.start_as_current_span("ytdl.rescue_age_restricted")
    async def rescue_age_restricted(
        cls,
        qo: QueueObject,
        error: BaseException,
        redis: Optional[aioredis.Redis],
    ) -> Optional[QueueObject]:
        """`qo` re-pointed at what music search answers its ask with, when its
        stream failed for an age check and the ask can be rebuilt — the search it
        resolved from (`resolved_from`, a Spotify track), or a typed one; else None.

        A flat resolve cannot see an age gate (it makes no player call), and a
        cached answer can name a video that has since been restricted, so either
        queues and fails here. The answer replaces the ask's source-cache entries,
        which still name the restricted video.
        See docs/ARCHITECTURE.md#an-age-restricted-top-hit."""
        if not isinstance(error, ExtractionError) or not error.age_restricted:
            return None
        asked = qo.resolved_from or _typed_search(qo.user_input)
        if asked is None:
            return None
        span = trace.get_current_span()
        span.set_attribute("ytdl.music_fallback", True)
        span.set_attribute("ytdl.music_fallback_trigger", "age_restricted_stream")
        failed = {error.video_id, _video_id_of(qo.webpage_url)} - {""}
        found = await cls._music_answer(
            asked.term,
            partial(
                cls._resolve_term,
                qo.requester,
                query_source=qo.query_source,
                queued_at=qo.queued_at,
                queue_position=qo.queue_position,
                source_id=qo.source_id,
                collection_id=qo.collection_id,
                redis=redis,
            ),
            # The first term of both ladders the ask could have taken (flat for a
            # TAIL, full at dequeue): whichever served the restricted video, the
            # next ask reads that one first.
            cache_terms=tuple(
                dict.fromkeys(
                    _search_terms(
                        asked.term,
                        isrc=asked.isrc,
                        expected_duration=asked.secs,
                        flat=flat,
                    )[0][1]
                    for flat in (True, False)
                )
            ),
            user_input=qo.user_input,
            redis=redis,
            pool_slot=None,
            expected_duration=asked.secs,
            exclude=frozenset(failed),
        )
        if found is None:
            return None
        return replace(
            qo,
            webpage_url=found.webpage_url,
            title=found.title,
            duration=found.duration,
            uploader=found.uploader,
            thumbnail=found.thumbnail,
        )

    @classmethod
    @_tracer.start_as_current_span("ytdl.resolve_term")
    async def _resolve_term(
        cls,
        requester: Union[discord.User, discord.Member],
        search: str,
        *,
        expected_duration: Optional[int] = None,
        query_source: str,
        queued_at: float,
        queue_position: int,
        user_input: Optional[str],
        source_id: str,
        collection_id: str,
        download: bool = False,
        ts: Optional[int] = None,
        redis: Optional[aioredis.Redis] = None,
        flat: bool = False,
        pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
    ) -> QueueObject:
        """One term resolved, or _NothingFound when yt-dlp answered with nothing
        playable — which is what lets yt_source try the next term. flat=True
        answers a SEARCH from one search POST when the first result is a plain
        video with a duration — no watch page, no player call, and no stream URL,
        which the prefetch fills later; anything else takes the full extraction.
        `expected_duration` chooses between the entries of a multi-result search
        (see select_search_entry). query_source, queued_at, queue_position and
        user_input are REQUIRED so the QueueObject leaves complete — a default would
        let a call site write a plausible zero — and so are
        `source_id`/`collection_id`, the ids of the PARSE this resolve serves
        (docs/ARCHITECTURE.md#source-identity): they cannot be read off the result,
        and the source cache is shared across asks, so a cache hit must take them
        from this caller. user_input None falls back to `search`, which is what the
        user typed only for a direct -play of one song; for an expanded collection
        `search` is a generated title, not the link -remove matches."""
        origin = user_input if user_input is not None else search
        trace.get_current_span().set_attribute("ytdl.search", search)
        # ts is excluded — a per-request playback offset, not part of the identity.
        cache_key = _source_cache_key(search)

        if redis is not None:
            cached = await cache_get(redis, cache_key)
            if cached is not None:
                trace.get_current_span().set_attribute("ytdl.source_cache_hit", True)
                trace.get_current_span().set_attribute(
                    "ytdl.result_title", cached.get("title", "")
                )
                stale = _source_entry_is_stale(cached)
                trace.get_current_span().set_attribute("ytdl.source_stale", stale)
                # A music answer stands until its TTL: the search a refresh would
                # re-run is the one that failed, and its answer would replace it.
                via_music = cached.get("via") == "music"
                if stale and not via_music and not is_link(search.strip()):
                    # Served now, refreshed behind the reply: what ages is the
                    # ranking a search resolved through, and a link's mapping is
                    # the link. Not awaited — this play uses the entry it has.
                    spawn_background(
                        _revalidate_source(
                            redis,
                            cache_key,
                            search,
                            expected_duration=expected_duration,
                        ),
                        _SOURCE_REVALIDATIONS,
                    )
                return _queue_object_from_identity(
                    SourceIdentity(
                        webpage_url=cached["webpage_url"],
                        title=cached["title"],
                        duration=cached.get("duration"),
                        uploader=cached.get("uploader"),
                        thumbnail=cached.get("thumbnail"),
                    ),
                    requester,
                    query_source=query_source,
                    queued_at=queued_at,
                    queue_position=queue_position,
                    user_input=origin,
                    source_id=source_id,
                    collection_id=collection_id,
                    ts=ts,
                )

        trace.get_current_span().set_attribute("ytdl.source_cache_hit", False)

        if flat:
            # Metadata only, no format selection. The stream URL is extracted later,
            # by the prefetch queue_put spawns.
            trace.get_current_span().set_attribute("ytdl.flat", True)
            flat_data = await _extract_for_source(
                _inflight_key(cache_key, "flat"),
                ExtractRequest(url=search, opts=_YTDL_FLAT_SEARCH_OPTS),
                search,
                pool_slot=pool_slot,
            )
            if flat_data is not None and _search_answered_with_nothing(flat_data):
                # The search answered with no results at all. The full path below
                # would re-send the same search POST and get the same empty page,
                # so this miss is final for the term.
                raise _nothing_playable(search)
            flat_entry = (
                _first_video_entry(flat_data, expected_duration=expected_duration)
                if flat_data is not None
                else None
            )
            flat_qobj = (
                _queue_object_from_flat_entry(
                    flat_entry,
                    requester,
                    query_source=query_source,
                    queued_at=queued_at,
                    queue_position=queue_position,
                    user_input=origin,
                    source_id=source_id,
                    collection_id=collection_id,
                    ts=ts,
                )
                if flat_entry is not None
                else None
            )
            if flat_qobj is not None:
                trace.get_current_span().set_attribute(
                    "ytdl.result_title", flat_qobj.title
                )
                if redis is not None:
                    await cache_set(
                        redis,
                        cache_key,
                        _source_cache_value(
                            SourceIdentity(
                                webpage_url=flat_qobj.webpage_url,
                                title=flat_qobj.title,
                                duration=flat_qobj.duration,
                                uploader=flat_qobj.uploader,
                                thumbnail=flat_qobj.thumbnail,
                            )
                        ),
                        _YT_SOURCE_TTL,
                    )
                return flat_qobj
            # A live entry, one without a duration, or no video among the entries:
            # take the full path on top of the flat POST already spent.
            trace.get_current_span().set_attribute("ytdl.flat_fallback", True)

        # The only path for a link: one stream-opts call yields identity AND a
        # playable stream URL, filling the ytdl:source and ytdl:stream caches from one
        # network round. It runs processed — data["url"] is the selected format.
        data = await _extract_for_source(
            _inflight_key(cache_key, "full"),
            ExtractRequest(
                url=search, opts=_YTDL_STREAM_SEARCH_OPTS, download=download
            ),
            search,
            pool_slot=pool_slot,
        )
        if data is None:
            # TODO: Replace the bare Exception on yt-dlp failure with typed errors.
            # Every failure mode raises the same untyped "Could not find song", so
            # callers cannot tell "no such video" from "extractor broken" from
            # "network down", and nothing can retry selectively.
            raise _NothingFound(Exception("Could not find song"))

        # Separate from `data` because a leaf (YTDLEntry) is not assignable back to the
        # result type, and "raw result" vs "chosen entry" are two things.
        selected = _first_video_entry(data, expected_duration=expected_duration)
        if selected is None or not str(selected.get("webpage_url", "")).startswith(
            ("https://", "http://")
        ):
            # Refused before the cache write below: an identity that is not a page
            # URL cannot be streamed, and cached it fails every play for 24h.
            raise _nothing_playable(search)
        if not selected.get("url"):
            # This path runs processed, so a result with no stream URL is one
            # yt-dlp could select no format for. It fails at stream time, where
            # the error looks unrelated to the search.
            log.warning(
                f"search result for {search!r} carries no stream URL "
                f"(title={selected.get('title')!r}) — playback will likely fail"
            )
        if download:
            # TODO: Implement or remove yt_source's dead download=True parameter.
            # It is accepted but does nothing — the file is never named or
            # returned, so a caller passing it silently gets streaming behavior.
            pass

        # cast: `selected` is one entry now, which the checker cannot verify.
        video_data = cast(YTDLVideoInfo, selected)

        webpage_url = video_data["webpage_url"]
        title = video_data.get("title", "")
        raw_duration = video_data.get("duration")
        duration = int(raw_duration) if raw_duration is not None else None
        uploader = video_data.get("uploader")
        thumbnail = video_data.get("thumbnail")
        trace.get_current_span().set_attribute("ytdl.result_title", title)
        if expected_duration is not None and duration is not None:
            trace.get_current_span().set_attribute(
                "ytdl.duration_delta_secs", abs(duration - expected_duration)
            )
        identity = SourceIdentity(
            webpage_url=webpage_url,
            title=title,
            duration=duration,
            uploader=uploader,
            thumbnail=thumbnail,
        )

        if redis is not None:
            await cache_set(
                redis, cache_key, _source_cache_value(identity), _YT_SOURCE_TTL
            )
            # Warms the stream cache from the same extraction, so queue_put's
            # prefetch_stream is a cache hit. STARTED, not awaited: the reply needs
            # identity, and the probe behind that write is a network round trip.
            # Whoever reaches the cache first joins that job through _stream_cache_get.
            _start_stream_warm(redis, _stream_cache_key(webpage_url), video_data)
            trace.get_current_span().set_attribute("ytdl.stream_warm_started", True)

        return _queue_object_from_identity(
            identity,
            requester,
            query_source=query_source,
            queued_at=queued_at,
            queue_position=queue_position,
            user_input=origin,
            source_id=source_id,
            collection_id=collection_id,
            ts=ts,
        )

    @staticmethod
    @_tracer.start_as_current_span("ytdl.yt_playlist")
    async def yt_playlist(
        url: str,
        requester: Union[discord.User, discord.Member],
        *,
        query_source: str,
        queued_at: float,
        queue_position: int,
        user_input: str,
        collection_id: str,
        redis: Optional[aioredis.Redis] = None,
        on_progress: Optional[ProgressFn] = None,
        pool_slot: Optional[contextlib.AbstractAsyncContextManager[Any]] = None,
    ) -> YoutubePlaylist:
        """Fetch flat entry metadata for every video in a YouTube playlist, with the
        playlist's title and the count of entries dropped as unavailable.

        query_source, queued_at, queue_position and user_input are REQUIRED (see
        yt_source). `queue_position` is the head's — track positions are derived
        per kept track below. `user_input` is the playlist link the user pasted,
        carried onto every track so -remove can match it, and `collection_id` is the
        list id that link named, stamped on every track for the same reason. A
        track's own `source_id` is read from the canonical `webpage_url` the walk
        returned, so a cached walk stamps exactly what a fresh one does.

        Cached and single-flighted: this is the most expensive resolve in the system
        (99s at 5,547 entries), and two users pasting one collection used to run two
        of them. See docs/ARCHITECTURE.md#the-playlist-cache.

        `on_progress` arms the streaming hook and subscribes to it. Without one the
        opts are the shared constant — no match_filter, no lazy_playlist. With one,
        the ENTRY LIST comes back identical and the info-dict does not: lazy
        extraction drops the top-level playlist_count, which nothing here reads, and
        keeps the top-level title, which is read.
        A caller that JOINS an
        extraction started without one gets no reports: it issues no request of its
        own, so there is nothing to arm."""
        span = trace.get_current_span()
        span.set_attribute("ytdl.url", url)
        cache_key = _playlist_cache_key(url)
        cached = await cache_get(redis, cache_key)
        span.set_attribute("ytdl.playlist_cache_hit", cached is not None)
        if cached is not None:
            title = cached.get("title")
            unavailable = cached.get("unavailable", 0)
            tracks = [_identity_from_wire(entry) for entry in cached.get("entries", [])]
        else:
            # The extraction is the publisher and the key names it, so two cards
            # on one playlist both move (see _progress_subscription).
            key = _inflight_key(cache_key, "playlist")
            with contextlib.ExitStack() as watching:
                if on_progress is not None:
                    watching.enter_context(_progress_subscription(key, on_progress))
                data = await _extract_once(
                    key,
                    ExtractRequest(
                        url=url,
                        opts=_playlist_opts(key if on_progress is not None else None),
                    ),
                    pool_slot=pool_slot,
                )
            if data is None:
                raise Exception(f"Could not fetch YouTube playlist: {url}")
            title = data.get("title") or None
            tracks, unavailable = _playlist_tracks(data, url)
            if tracks:
                # An empty result is not cached: a private or unavailable playlist
                # extracts to no entries too, and a quarter hour is a long time to
                # answer a retry with the same nothing.
                await cache_set(
                    redis,
                    cache_key,
                    {
                        "title": title,
                        "unavailable": unavailable,
                        "entries": [_identity_to_wire(track) for track in tracks],
                    },
                    _YT_PLAYLIST_TTL,
                )
        span.set_attribute("ytdl.playlist_size", len(tracks))
        # Positions derive from the KEPT tracks, so the entries _playlist_tracks
        # dropped leave no gaps.
        return YoutubePlaylist(
            title=title,
            tracks=[
                _queue_object_from_identity(
                    track,
                    requester,
                    query_source=query_source,
                    queued_at=queued_at,
                    queue_position=queue_position + offset,
                    user_input=user_input,
                    source_id=played_id_of(track.webpage_url),
                    collection_id=collection_id,
                )
                for offset, track in enumerate(tracks)
            ],
            unavailable=unavailable,
        )
