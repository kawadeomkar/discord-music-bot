import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Final, Literal, Optional, Union
from urllib.parse import SplitResult, parse_qs, parse_qsl, urlencode, urlsplit

from src.util import get_logger, safe_label

log = get_logger(__name__)

# YouTube's older share format (?t=1m30s, ?t=90s, ?t=1h2m3s), still emitted by
# older clients and re-pasted for years.
_HMS_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")

# The clock a user reads off a player, accepted by parse_start_offset alone:
# YouTube's `t=` never emits it, so widening parse_timestamp would change what a
# pasted link means.
_CLOCK_RE: Final[re.Pattern[str]] = re.compile(r"(?:(\d+):)?(\d+):(\d{2})")

# Longer than any song, and the bound on what reaches ffmpeg's `-ss` and the
# embeds that render an offset back.
MAX_START_OFFSET_SECS: Final = 24 * 3600

# Quoted back to the user when their timestamp does not parse; beside the regex
# so the accepted shapes have one definition.
TIMESTAMP_FORMATS: Final = "`90`, `90s`, `1m30s`, `2h30m15s`"

# The same list for `--timestamp`, which takes the clock form on top.
START_OFFSET_FORMATS: Final = "`1:32`, `2:04:30`, `90`, `90s`, `2h30m15s`"


def parse_timestamp(raw: str) -> Optional[int]:
    """Seconds from a YouTube `t`/`ts` value (bare seconds or the colon-free
    HMS form), or None. Never raises: an unparseable timestamp must degrade to
    "play from the start", not to "this wasn't a URL" — a ValueError out of
    parse_url turns the whole link into a YouTube search for its text."""
    raw = raw.strip().lower()
    if not raw:
        return None
    # isdecimal, not isdigit: isdigit is True for `²` and `①`, which int()
    # rejects, and this promises never to raise.
    if raw.isdecimal():
        return int(raw)
    match = _HMS_RE.fullmatch(raw)
    # An all-optional pattern also matches the empty string, so require a group.
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def parse_start_offset(raw: str) -> Optional[int]:
    """Seconds from a `--timestamp` value, or None if it isn't one. The clock
    form first, then everything `t=` takes. Seconds must be under 60, and so
    must the minutes of a three-part clock: `1:75` is a typo, and reading it as
    135 would seek somewhere the user did not name. A two-part `120:00` is 120
    minutes, which is its only reading."""
    raw = raw.strip().lower()
    clock = _CLOCK_RE.fullmatch(raw)
    if clock is None:
        return parse_timestamp(raw)
    hours, minutes, seconds = clock.groups()
    if int(seconds) >= 60 or (hours is not None and int(minutes) >= 60):
        return None
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)


# The unparseable `t=` is quoted inside a sentence, and a pasted URL fragment
# can be arbitrarily long. Public: the `--timestamp` flag echoes its own value
# back the same way.
TIMESTAMP_ECHO_MAX: Final = 40
# Likewise the path segment an unsupported Spotify link names as its type.
_SPOTIFY_KIND_ECHO_MAX = 40
# Spotify ids are base62.
_SPOTIFY_ID_RE = re.compile(r"[A-Za-z0-9]+")


def timestamp_warning(
    source: Union[SpotifySource, YTSource, SoundcloudSource],
) -> Optional[str]:
    """One line naming a `t=` value that did not parse, or None. Text rather
    than an embed: this module stays free of discord. Stated because something
    the user wrote in their own URL changed where the song starts."""
    if not isinstance(source, YTSource) or source.bad_timestamp is None:
        return None
    # safe_label: rendered inside a code span, and a backtick would close it.
    shown = safe_label(source.bad_timestamp, TIMESTAMP_ECHO_MAX)
    return (
        f"⚠️ Couldn't read the timestamp `{shown}` in that link — starting from "
        f"the beginning. YouTube's `t=` takes {TIMESTAMP_FORMATS}."
    )


class URLSource(Enum):
    SPOTIFY = "spotify"
    YOUTUBE = "youtube"
    SOUNDCLOUD = "soundcloud"
    # Any host not special-cased (tiktok, vimeo, …): handed straight to yt-dlp,
    # rejected only if it reports the site unsupported (YTDL.yt_source).
    OTHER = "other"
    # No URL at all — a plaintext search term.
    SEARCH = "search"


# The persisted "how was this asked for" token (play_history.query_source).
# Constants for the special-cased services, so youtu.be collapses onto its
# service; only the generic branch parses a hostname.
QUERY_SOURCE_YOUTUBE: Final[str] = "youtube.com"
QUERY_SOURCE_SPOTIFY: Final[str] = "spotify.com"
QUERY_SOURCE_SOUNDCLOUD: Final[str] = "soundcloud.com"
QUERY_SOURCE_SEARCH: Final[str] = "search"

# The token domain, mirrored by play_history's query_source CHECK; HistoryEntry
# clamps anything else to the unknown sentinel.
_QUERY_HOST_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9.-]{1,64}")


def normalize_query_host(host: str) -> str:
    """A parsed host as the archive stores it: lowercased, leading `www.`
    dropped, empty when not host-shaped (parse_url's host group admits `_` and
    non-ASCII letters)."""
    cleaned = host.strip().lower().removeprefix("www.")
    return cleaned if _QUERY_HOST_RE.fullmatch(cleaned) else ""


class SourceType(Enum):
    """What a parsed link queues: one song, or a list `-play` expands."""

    TRACK = "track"
    PLAYLIST = "playlist"
    ALBUM = "album"


# The types one link expands into many queue items, so they answer collection_id.
_SPOTIFY_COLLECTIONS: Final = (SourceType.PLAYLIST, SourceType.ALBUM)


class UnsupportedSpotifyLinkError(Exception):
    """A Spotify URL this bot cannot queue: a type it does not take (/artist/,
    /show/), a type with no id, or an id that is not one. Not a ValueError, which
    parse_input reads as "not a URL" and turns into a YouTube search for the link
    itself."""

    @property
    def user_message(self) -> str:
        """The message, already written for the channel, under the name
        _command_error renders without the class-name prefix."""
        return str(self)


def is_mix(list_id: str) -> bool:
    """A YouTube Mix, which yt-dlp walks one window at a time. A curated
    `RDCLAK5uy_` list shares the prefix but has a page and a header count, and the
    tab extractor walks it without repeating itself."""
    return list_id.startswith("RD") and not list_id.startswith("RDCLAK5uy_")


# Each of the three sources carries two ids, "" when the link names none:
# `source_id`, the one item it points at, and `collection_id`, the list `-play`
# expands it into. Formats: docs/ARCHITECTURE.md#source-identity.
@dataclass(frozen=True, slots=True, kw_only=True)
class SpotifySource:
    type: SourceType
    id: str
    process: bool = True
    stype: URLSource = URLSource.SPOTIFY

    @property
    def url(self) -> str:
        """The canonical open.spotify.com link, without the locale or the share
        parameters the pasted one may carry."""
        return f"https://open.spotify.com/{self.type.value}/{self.id}"

    @property
    def source_id(self) -> str:
        return self.id if self.type is SourceType.TRACK else ""

    @property
    def collection_id(self) -> str:
        """An album is a collection too: one link, many queue items."""
        return self.id if self.type in _SPOTIFY_COLLECTIONS else ""


# slots: one instance per parsed input, and a playlist parse is on the -play path.
# Keep the class free of __dict__ readers (asdict/vars) and off any pickle path.
@dataclass(frozen=True, slots=True, kw_only=True)
class YTSource:
    """A YouTube track or playlist, a link handed to yt-dlp, or a `ytsearch:`
    term, with an optional `ts` start offset. `index` (1-based start position) is
    set on the playlist branch only. `source_id` also tells the enqueue path
    whether `ts` belongs to the playlist track it queues first."""

    url: Optional[str] = None
    ytsearch: Optional[str] = None
    ts: Optional[int] = None
    process: Optional[bool] = None
    stype: URLSource = URLSource.YOUTUBE
    type: SourceType = SourceType.TRACK
    collection_id: str = ""
    index: Optional[int] = None
    source_id: str = ""
    # The raw `t`/`ts` value that failed to parse, set only when no usable
    # timestamp was found. Read once at the command layer, never persisted.
    bad_timestamp: Optional[str] = None
    # How the song was asked for (query_source_of), carried onto the queue item
    # this resolves into so a Spotify track still archives as Spotify.
    query_source: str = ""

    @property
    def playlist_url(self) -> str:
        """Canonical playlist URL for a type=PLAYLIST source: the pasted URL,
        else rebuilt from collection_id. One spelling for the
        enqueue/interject/resolve paths."""
        return self.url or youtube_playlist_url(self.collection_id)


def youtube_playlist_url(list_id: str) -> str:
    """The playlist page a `list=` id names. Also what `-remove` offers when a
    song's link took one track out of a collection that is still queued."""
    return f"https://www.youtube.com/playlist?list={list_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class SoundcloudSource:
    # TODO: SoundCloud timestamp links are ignored, so the track always starts at 0:00.
    # parse_url() reads `t`/`ts` for youtube.com only, so `ts` is never populated;
    # `-play --timestamp` is how a SoundCloud track gets a start offset today.
    url: str
    ts: Optional[int] = None
    process: bool = False
    stype: URLSource = URLSource.SOUNDCLOUD
    # `user/slug`, or `user/sets/slug` for a set, which queues only its first
    # track. Stored rather than derived: a split and up to three regexes, and
    # `-remove` reads it several times per in-flight request.
    source_id: str = field(default="", init=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "source_id", _soundcloud_id(_split_link(self.url).path)
        )

    @property
    def collection_id(self) -> str:
        return ""


# What a parse of one input is. Named because it travels: -play hands it to the
# resolve, and a PlayRequest carries it so -remove never parses a query twice.
ParsedSource = Union[SpotifySource, YTSource, SoundcloudSource]


# The shape every YouTube identity this bot mints carries — `_flat_entry_fields`
# builds it from the entry's own id — so the id is the whole tail.
_MINTED_WATCH_URL: Final = "https://www.youtube.com/watch?v="


def played_id_of(webpage_url: str) -> str:
    """The id a RESOLVED url plays as, in `source_id`'s format: a YouTube watch
    page gives its video id, a SoundCloud permalink its `user/slug`, anything else
    "". What an item plays as is not what was asked for whenever the ask was a
    search, a Spotify link or a short link, which is why this is read from the url
    rather than stamped. See docs/ARCHITECTURE.md#source-identity.

    The minted shape is answered by a prefix test and one regex: a 5,000-track
    playlist walk reads this once per track, and the full parse is a urlsplit and a
    query parse for an id already sitting at the end of the string."""
    tail = webpage_url[len(_MINTED_WATCH_URL) :]
    if webpage_url.startswith(_MINTED_WATCH_URL) and _YOUTUBE_VIDEO_ID.fullmatch(tail):
        return tail
    if not is_link(webpage_url):
        return ""
    source = parse_url(webpage_url)
    if isinstance(source, YTSource):
        return source.source_id if source.stype is URLSource.YOUTUBE else ""
    if isinstance(source, SoundcloudSource):
        return source.source_id
    return ""


def query_source_of(
    source: Union[SpotifySource, YTSource, SoundcloudSource],
) -> str:
    """The query-source token for a parsed input. YTSource carries its own; the
    other two are consumed at resolve time, so their token is a constant."""
    if isinstance(source, YTSource):
        return source.query_source
    if isinstance(source, SpotifySource):
        return QUERY_SOURCE_SPOTIFY
    return QUERY_SOURCE_SOUNDCLOUD


# What the replies call a collection. A Literal, so a reply that takes one cannot
# be handed a guess, and one with no default cannot forget it.
CollectionNoun = Literal["playlist", "album"]


def collection_noun(
    source: Union[SpotifySource, YTSource, SoundcloudSource],
) -> CollectionNoun:
    """What the replies call a collection: a Spotify album is the one that is not
    a playlist."""
    is_album = isinstance(source, SpotifySource) and source.type is SourceType.ALBUM
    return "album" if is_album else "playlist"


def _playlist_index(raw: str) -> Optional[int]:
    """YouTube's 1-based `index=` param, or None when unparseable or below 1.
    Never raises: parse_url's ValueError means "not a URL at all"."""
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def _last(args: dict[str, list[str]], key: str) -> Optional[str]:
    """Last value of a repeated query key."""
    values = args.get(key)
    return values[-1] if values else None


def _first(args: dict[str, list[str]], key: str) -> str:
    """First value of a repeated query key, or "": the one yt-dlp reads for
    `v` and `list`, so the id is the one that plays."""
    values = args.get(key)
    return values[0] if values else ""


# A token longer than this is searched for, never read as a link.
LINK_MAX_CHARS: Final = 2048

# Anchored, so re.match tries one start position, and every quantified run stops
# at a literal its own class cannot match, so even a failing match is linear. A
# token is a link only when a dotted host, with or without a port, is followed by
# `/`, which keeps `will.i.am` a search. The group is the host alone.
# See docs/ARCHITECTURE.md#source-resolution.
_LINK_RE: Final = re.compile(
    r"(?:https?://)?(?:www\.)?([\w-]+(?:\.[\w-]+)+)(?::\d{1,5})?/", re.IGNORECASE
)

# `spotify:track:<id>`, and the legacy `spotify:user:<name>:playlist:<id>`.
_SPOTIFY_URI_RE: Final = re.compile(
    r"spotify:(?:user:[^:]+:)?(track|album|playlist|artist|episode|show)"
    r":([0-9A-Za-z]{22})"
)
# Public: short_links accepts a redirect to any host a paste of the same link
# would have been played from.
SPOTIFY_HOSTS: Final = ("open.spotify.com", "spotify.com", "play.spotify.com")

# What a sentence leaves on the end of a pasted link.
_TRAILING_PUNCTUATION: Final = ".,!?;:"
# The single-character pairs a link is wrapped in: `<link>` suppresses Discord's
# embed, `` `link` `` is a code span, and a sentence puts one in parentheses.
_WRAPPER_PAIRS: Final = ("<>", "``", "()")
# The deepest nesting a message renders is `||[text](<link>)||`.
_UNWRAP_PASSES: Final = 3


def unwrap(token: str) -> str:
    """The link inside the markup a message wraps one in: the pairs above,
    `||link||` (a spoiler) and `[text](link)` (a masked link). String methods
    only, so the cost stays linear in the token."""
    for _ in range(_UNWRAP_PASSES):
        token = token.rstrip(_TRAILING_PUNCTUATION)
        if len(token) > 2 and token[0] + token[-1] in _WRAPPER_PAIRS:
            token = token[1:-1]
        elif len(token) > 4 and token.startswith("||") and token.endswith("||"):
            token = token[2:-2]
        elif token.startswith("[") and token.endswith(")") and "](" in token:
            token = token[token.index("](") + 2 : -1]
        else:
            return token
    return token.rstrip(_TRAILING_PUNCTUATION)


def _is_spotify_uri(token: str) -> bool:
    return token[:8].lower() == "spotify:"


def is_link(text: str) -> bool:
    """Whether parse_url reads this unwrapped token as a link rather than words
    to search with. The link-or-text decisions made outside the parser ask this,
    so none of them can disagree with the route a `-play` took."""
    if len(text) > LINK_MAX_CHARS or len(text.split(None, 1)) != 1:
        return False
    if _is_spotify_uri(text):
        return _SPOTIFY_URI_RE.fullmatch(text) is not None
    return _LINK_RE.match(text) is not None


def parse_url(url: str) -> Union[SpotifySource, YTSource, SoundcloudSource]:
    """Parse one token into a source dataclass. Raises ValueError when the token
    is not a link, which parse_input answers with a search, and
    UnsupportedSpotifyLinkError for a Spotify link that is not a track or
    playlist."""
    return _parse_link(url, decode_nested=True)


def _parse_link(
    token: str, *, decode_nested: bool
) -> Union[SpotifySource, YTSource, SoundcloudSource]:
    if len(token) > LINK_MAX_CHARS:
        raise ValueError("Too long to be a link")
    link = unwrap(token)
    if _is_spotify_uri(link):
        uri = _SPOTIFY_URI_RE.fullmatch(link)
        if uri is None:
            raise ValueError(f"Not a recognised URL: {token!r}")
        return _spotify_source(uri.group(1), uri.group(2))
    match = _LINK_RE.match(link)
    if match is None:
        raise ValueError(f"Not a recognised URL: {token!r}")
    # Hosts are case-insensitive and yt-dlp's extractors are not, so the link
    # handed on has its scheme and host lowercased; the path keeps its case.
    link = link[: match.end()].lower() + link[match.end() :]
    host = match.group(1).lower()
    parts = _split_link(link)
    args = parse_qs(parts.query)

    if host in ("youtube.com", "youtu.be"):
        if (
            decode_nested
            and host == "youtube.com"
            and parts.path == "/attribution_link"
        ):
            # A share link carrying the path it redirects to, decoded once.
            # `//` is excluded: that is protocol-relative, naming a host rather
            # than the path this link stands for.
            inner = _last(args, "u")
            if (
                inner is not None
                and inner.startswith("/")
                and not inner.startswith("//")
            ):
                return _parse_link(
                    f"https://www.youtube.com{inner}", decode_nested=False
                )
        return _youtube_source(link, host, parts.path, args)
    if host in SPOTIFY_HOSTS:
        return _spotify_source(*_spotify_path(parts.path))
    if host == "soundcloud.com":
        return SoundcloudSource(url=link, process=True)
    # A host that is not special-cased goes to yt-dlp, which rejects an
    # unsupported site itself (YTDL.yt_source). Routed like a bare YouTube watch
    # URL, queueing one song; the host is what the archive records. A YouTube or
    # SoundCloud host routed here still names that service's item.
    return YTSource(
        url=link,
        process=True,
        stype=URLSource.OTHER,
        source_id=(
            _youtube_video_id(host, parts.path, args)
            if is_youtube_host(host)
            else _soundcloud_id(parts.path)
            if host == SOUNDCLOUD_PHONE_HOST
            else _page_id(parts)
        ),
        query_source=normalize_query_host(host),
    )


def _split_link(link: str) -> SplitResult:
    """urlsplit of a parsed link, which may have no scheme: without the `//`,
    urlsplit reads the host as part of the path."""
    return urlsplit(link if link.startswith(("http://", "https://")) else f"//{link}")


# `watch?v=`'s value and the path ids: 11 URL-safe base64 characters, and
# case-sensitive. A longer `v` is not an id, although yt-dlp plays its prefix.
_YOUTUBE_VIDEO_ID: Final = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_LIST_ID: Final = re.compile(r"[A-Za-z0-9_-]{2,64}")
_YOUTUBE_ID_PATHS: Final = frozenset({"shorts", "live", "embed", "v", "e"})
# Both are exactly 11 id characters, and neither is a video: yt-dlp routes them to
# its playlist and live-embed extractors.
_YOUTUBE_EMBED_WORDS: Final = frozenset({"videoseries", "live_stream"})
# SoundCloud's phone host: routed OTHER like any link, yet it names a SoundCloud
# track by the same path its `soundcloud.com` link does.
SOUNDCLOUD_PHONE_HOST: Final[str] = "m.soundcloud.com"
_YOUTUBE_DOMAINS: Final = (
    "youtube.com",
    "youtube-nocookie.com",
    "youtubekids.com",
    "youtu.be",
)


def is_youtube_host(host: str) -> bool:
    """A YouTube domain or one subdomain of it (`m.`, `music.`, `gaming.`). Only
    `youtube.com` and `youtu.be` are ROUTED as YouTube — the rest go to yt-dlp as
    any other link — so this answers what a host is, not how it is played."""
    return host in _YOUTUBE_DOMAINS or host.partition(".")[2] in _YOUTUBE_DOMAINS


def _youtube_video_id(host: str, path: str, args: dict[str, list[str]]) -> str:
    segments = path.strip("/").split("/")
    if host == "youtu.be":
        candidate = segments[0].split("&", 1)[0]
    elif len(segments) >= 2 and segments[0] in _YOUTUBE_ID_PATHS:
        candidate = "" if segments[1] in _YOUTUBE_EMBED_WORDS else segments[1]
    elif segments[0] in ("", "watch"):
        candidate = _first(args, "v")
    else:
        return ""
    return candidate if _YOUTUBE_VIDEO_ID.fullmatch(candidate) else ""


# Query keys that only record who shared a link or where it was clicked. Nothing
# else is dropped: on other sites a key can be access, like Vimeo's `h=`.
_TRACKING_KEYS: Final = frozenset(
    {"si", "fbclid", "gclid", "igsh", "ref", "is_from_webapp", "sender_device"}
)


def _page_id(parts: SplitResult) -> str:
    """A link to another site as one spelling: host and port without `www.`, path
    without a trailing `/`, the query less tracking keys and sorted, no scheme and
    no fragment. The path keeps its case."""
    kept = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in _TRACKING_KEYS and not key.startswith("utm_")
    )
    page = parts.netloc.removeprefix("www.") + parts.path.rstrip("/")
    return f"{page}?{urlencode(kept)}" if kept else page


_SOUNDCLOUD_NAME: Final = re.compile(r"[\w-]+")
_SOUNDCLOUD_SET_NAME: Final = re.compile(r"[\w:-]+")
_SOUNDCLOUD_TOKEN: Final = re.compile(r"s-[A-Za-z0-9]+")
# A user's own pages, which share the `/<user>/<slug>` shape with a track.
_SOUNDCLOUD_USER_PAGES: Final = frozenset(
    {"tracks", "albums", "sets", "reposts", "likes", "spotlight", "comments"}
)


def _soundcloud_id(path: str) -> str:
    """`user/slug` or `user/sets/slug` from a soundcloud.com path, lowercased
    because SoundCloud resolves paths case-insensitively, and without a private
    link's `s-` token, which grants access and names nothing."""
    segments = path.strip("/").split("/")
    if len(segments) in (3, 4) and segments[1] == "sets":
        user, _, name, *token = segments
        kind, valid_name = "sets/", _SOUNDCLOUD_SET_NAME.fullmatch(name)
    elif len(segments) in (2, 3):
        user, name, *token = segments
        kind = ""
        valid_name = (
            _SOUNDCLOUD_NAME.fullmatch(name)
            and name not in _SOUNDCLOUD_USER_PAGES
            and not (user == "stations" and name.startswith("track"))
        )
    else:
        return ""
    if (
        not valid_name
        or not _SOUNDCLOUD_NAME.fullmatch(user)
        or (token and not _SOUNDCLOUD_TOKEN.fullmatch(token[0]))
    ):
        return ""
    return f"{user}/{kind}{name}".lower()


def _youtube_source(
    link: str, host: str, path: str, args: dict[str, list[str]]
) -> YTSource:
    ts: Optional[int] = None
    # `t` and `ts` are one parameter under two names; `ts` wins if both.
    unparsed: list[str] = []
    for key in ("t", "ts"):
        for raw in args.get(key, []):
            parsed = parse_timestamp(raw)
            if parsed is None:
                # Keep the URL and start at 0:00 (see parse_timestamp).
                log.info(f"Ignoring unparseable timestamp {raw!r} in {link!r}")
                unparsed.append(raw)
            else:
                ts = parsed
    # Reported only when nothing usable was found: a bad `t` beside a good
    # `ts` does start where the user asked.
    bad_timestamp = unparsed[-1] if ts is None and unparsed else None
    source_id = _youtube_video_id(host, path, args)
    collection_id = _youtube_list_id(args)
    if not collection_id:
        return YTSource(
            url=link,
            ts=ts,
            process=False,
            source_id=source_id,
            bad_timestamp=bad_timestamp,
            query_source=QUERY_SOURCE_YOUTUBE,
        )
    raw_index = _last(args, "index")
    return YTSource(
        url=link,
        ts=ts,
        process=False,
        type=SourceType.PLAYLIST,
        collection_id=collection_id,
        index=_playlist_index(raw_index) if raw_index is not None else None,
        source_id=source_id,
        bad_timestamp=bad_timestamp,
        query_source=QUERY_SOURCE_YOUTUBE,
    )


def _youtube_list_id(args: dict[str, list[str]]) -> str:
    """The first `list=`, which is the one yt-dlp expands, or "" when it is not
    a list id. A link without one queues the video alone."""
    list_id = _first(args, "list")
    return list_id if _YOUTUBE_LIST_ID.fullmatch(list_id) else ""


def _spotify_path(path: str) -> tuple[str, str]:
    """(kind, id) from a Spotify link's path. The `intl-<locale>` segment a
    localized client adds, the `embed` player's, and the legacy
    `/user/<name>/playlist/<id>` shape all name the same item."""
    segments = path.strip("/").split("/")
    if len(segments) >= 4 and segments[0] == "user" and segments[2] == "playlist":
        return "playlist", segments[3]
    if segments[0].startswith("intl-"):
        segments = segments[1:]
    if segments and segments[0] in ("embed", "embed-podcast"):
        segments = segments[1:]
    kind = segments[0] if segments else ""
    return kind, segments[1] if len(segments) > 1 else ""


def _spotify_source(kind: str, spotify_id: str) -> SpotifySource:
    """One Spotify link's source, or the refusal that says which part of it the
    bot cannot use. The supported list is built from the enum, so adding a type
    cannot leave a stale message behind."""
    try:
        spotify_type = SourceType(kind)
    except ValueError:
        values = [t.value for t in SourceType]
        supported = ", ".join(values[:-1]) + f" or {values[-1]}"
        # The segment is the user's own text on its way into an embed.
        shown = safe_label(kind, _SPOTIFY_KIND_ECHO_MAX)
        # `from None`: the enum lookup's ValueError is not the user's error.
        raise UnsupportedSpotifyLinkError(
            f"Spotify '{shown}' links aren't supported — try a {supported} link."
            if shown
            else f"That Spotify link doesn't point at a {supported}."
        ) from None
    if not spotify_id:
        raise UnsupportedSpotifyLinkError(
            f"That Spotify {kind} link has no id — copy the full link."
        )
    if not _SPOTIFY_ID_RE.fullmatch(spotify_id):
        # The id goes into the API path, the cache key and the card's link.
        raise UnsupportedSpotifyLinkError(
            f"That Spotify {kind} link's id doesn't look right — copy the link "
            "again from Spotify."
        )
    log.info(f"Spotify source ID: {spotify_id}")
    return SpotifySource(type=spotify_type, id=spotify_id, process=True)


def unquote_argument(text: str) -> str:
    """Drop one matched pair of surrounding quotes. discord.py's `read_rest()`
    hands consume-rest arguments through with their quotes: parse_url drags the
    trailing one into the path, and a quoted search stores `"some song"` as the
    origin `-remove some song` cannot match. Only a whole argument wrapped at
    both ends, never down to nothing; runs twice (here and at the command), so
    it must be safe twice. `<link>` is the same case: Discord's own wrapper for a
    link whose embed is suppressed, which -remove already strips from its needle."""
    for opener, closer in (('"', '"'), ("'", "'")):
        if len(text) > 2 and text.startswith(opener) and text.endswith(closer):
            return text[1:-1]
    if len(text) > 2 and text[0] == "<" and text[-1] == ">" and " " not in text:
        return text[1:-1]
    return text


def parse_input(user_input: str) -> Union[SpotifySource, YTSource, SoundcloudSource]:
    """Entry point for command input. What is one token once Discord's wrappers
    are off goes to parse_url (a masked link's text can hold spaces, a link
    cannot); anything else, or a token parse_url does not read as a link, is a
    YouTube search. Reads only what the caller passes, so a stripped flag is
    gone."""
    text = unquote_argument(" ".join(user_input.split()))
    link = unwrap(text)
    if len(link.split(None, 1)) == 1:
        try:
            return parse_url(link)
        except ValueError:
            pass
    return YTSource(
        ytsearch=f"ytsearch:{text}",
        process=True,
        stype=URLSource.SEARCH,
        query_source=QUERY_SOURCE_SEARCH,
    )
