"""Short links: a `spotify.link`, `spotify.app.link` or `on.soundcloud.com` code,
resolved to the link it stands for before `-play` parses it.

Resolving one fetches a URL a user supplied, so every constraint in this module is
part of the feature: an exact host allowlist, a target rebuilt from the code alone,
one request that never follows a redirect, a cookie-less session, a bound on
concurrent resolves, and a cache that never records a failure.
See docs/ARCHITECTURE.md#short-links.
"""

import asyncio
import re
from enum import Enum
from typing import Final, Optional
from urllib.parse import urlsplit

import aiohttp
import redis.asyncio as aioredis
from opentelemetry import trace

from src import config
from src.redis_client import cache_get, cache_set
from src.sources import (
    LINK_MAX_CHARS,
    ParsedSource,
    SPOTIFY_HOSTS,
    URLSource,
    UnsupportedSpotifyLinkError,
    YTSource,
    parse_input,
)
from src.telemetry import get_tracer
from src.util import get_logger

log = get_logger(__name__)
_tracer = get_tracer(__name__)


# Each short host, and the only hosts its redirect may name. Anything else is
# never requested, and a redirect anywhere else is not a resolve.
# Each shortener's own service, spelled every way the PARSER accepts it: a target
# this refuses is answered "that link doesn't lead to a song", so a host the bot
# plays from a paste has to be a host it plays from a redirect.
_ACCEPTED_TARGETS: Final[dict[str, frozenset[str]]] = {
    "spotify.link": frozenset(SPOTIFY_HOSTS),
    "spotify.app.link": frozenset(SPOTIFY_HOSTS),
    "on.soundcloud.com": frozenset({"soundcloud.com", "m.soundcloud.com"}),
}
_SPOTIFY_SHORT_HOSTS: Final = frozenset({"spotify.link", "spotify.app.link"})

# A short link's path is its code and nothing else.
_CODE: Final = re.compile(r"/([A-Za-z0-9]{1,32})/?")
_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})

# Named, not a browser's: a browser UA gets spotify.app.link's HTML page instead of
# the redirect.
_USER_AGENT: Final = "discord-music-bot short-link resolver"
_RESOLVED_TTL_SECS: Final = 24 * 3600
_DEAD_TTL_SECS: Final = 3600
# A 429 or a 5xx is the one answer that means stop asking. Short, because the
# shortener is expected back; written at all, because the gate's own rate is what
# the next request would arrive at.
_REFUSED_TTL_SECS: Final = 60


def _budget() -> float:
    """The whole budget for one resolve: the wait for a gate slot and the request.
    Two of the knob, because each is bounded by it and a burst has to be able to
    wait out the resolve ahead of it."""
    return config.short_link_timeout_secs() * 2


class Outcome(Enum):
    RESOLVED = "resolved"
    # A definite answer that is not a redirect to an accepted host: cached.
    DEAD = "dead"
    # No answer to judge (a timeout, a network error, a 429 or 5xx): never cached.
    FAILED = "failed"


class UnresolvedShortLinkError(Exception):
    """A Spotify short link that did not resolve. yt-dlp cannot play one, so the
    command fails with this rather than handing it on. Not a ValueError, which
    parse_input answers with a search."""

    def __init__(self, outcome: Outcome = Outcome.DEAD) -> None:
        self.outcome = outcome
        super().__init__(
            "Couldn't open that short link just now; paste the full link."
            if outcome is Outcome.FAILED
            else "That short link doesn't lead to a song or playlist; open it and "
            "paste the full link."
        )

    @property
    def user_message(self) -> str:
        return str(self)


_session: Optional[aiohttp.ClientSession] = None
# One-shot, like the stream-probe session: nothing may rebuild it after close.
_session_closed = False
_gate: Optional[asyncio.Semaphore] = None
_gate_loop: Optional[asyncio.AbstractEventLoop] = None


class ShortLinkSessionClosed(RuntimeError):
    """Raised when a resolve is attempted after the session is closed for good."""


def _get_session() -> aiohttp.ClientSession:
    """The resolver's own session, created on first use so it binds to the running
    loop. DummyCookieJar: the hosts are the allowlist's, but a cookie one of them
    sets must still never reach another request."""
    global _session
    if _session_closed:
        raise ShortLinkSessionClosed("short-link session is closed")
    if _session is None or _session.closed:
        # No default timeout: the session outlives every knob change, so each
        # request passes its own (_request).
        _session = aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            headers={"User-Agent": _USER_AGENT},
        )
    return _session


async def close_session() -> None:
    """Release the session for good (MusicBotApp.close()); safe to call twice.
    Errors propagate — the call site guards this step."""
    global _session, _session_closed
    _session_closed = True
    session, _session = _session, None
    if session is not None and not session.closed:
        await session.close()


def _resolve_slot() -> asyncio.Semaphore:
    """The process-wide bound on concurrent resolves. Rebuilt when the running
    loop changes — a Semaphore binds to the first loop that awaits it, and cannot
    be resized, so the knob's value is the one this was built with."""
    global _gate, _gate_loop
    loop = asyncio.get_running_loop()
    if _gate is None or _gate_loop is not loop:
        _gate = asyncio.Semaphore(config.short_link_concurrency())
        _gate_loop = loop
    return _gate


def short_link(source: ParsedSource) -> Optional[tuple[str, str]]:
    """(host, code) when the parser read this input as a link to a short host,
    else None. The host is the parser's lowercased one, and the code must be the
    whole path: scheme, port, userinfo and query are never used."""
    if not isinstance(source, YTSource) or source.stype is not URLSource.OTHER:
        return None
    host = source.query_source
    if host not in _ACCEPTED_TARGETS or source.url is None:
        return None
    link = source.url
    path = urlsplit(link if link.startswith(("http://", "https://")) else f"//{link}")
    code = _CODE.fullmatch(path.path)
    return (host, code.group(1)) if code else None


def _accepted(host: str, status: int, location: Optional[str]) -> Optional[str]:
    """The redirect target, when this answer resolves the link: a redirect status
    and a Location that is an https link to one of the short host's targets, with
    a path, no port, no userinfo and no whitespace.

    The path and the whitespace are part of the test because `parse_input` answers
    "not a link" with a YouTube SEARCH for the text it was given: a target of
    `https://open.spotify.com` alone, or one with a space in it, would be played as
    a search for that string, and cached as a resolved answer for a day."""
    if status not in _REDIRECTS or not location or len(location) > LINK_MAX_CHARS:
        return None
    if not location.isprintable() or any(ch.isspace() for ch in location):
        return None
    try:
        target = urlsplit(location)
        port = target.port
    except ValueError:
        return None
    if (
        target.scheme != "https"
        or port is not None
        or target.username is not None
        or not target.path.strip("/")
        or (target.hostname or "") not in _ACCEPTED_TARGETS[host]
    ):
        return None
    return location


def _cache_key(host: str, code: str) -> str:
    return f"shortlink:v1:{host}/{code}"


async def _request(host: str, code: str) -> tuple[Outcome, Optional[str], int]:
    """One GET of `https://<host>/<code>`, never following the redirect, never
    reading the body. (outcome, target, status); status 0 when none arrived."""
    try:
        # The budget covers the gate wait too: a burst of pastes queues here, and
        # the caller is holding a `-play` open with nothing on screen but typing.
        async with asyncio.timeout(_budget()):
            async with _resolve_slot():
                session = _get_session()
                async with session.get(
                    f"https://{host}/{code}",
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(
                        total=config.short_link_timeout_secs()
                    ),
                ) as response:
                    status = response.status
                    location = response.headers.get("Location")
                    response.close()
    except (aiohttp.ClientError, TimeoutError, OSError, ShortLinkSessionClosed) as e:
        log.warning(f"short link {host}/{code} did not resolve: {e}")
        return Outcome.FAILED, None, 0
    if status == 429 or status >= 500:
        return Outcome.FAILED, None, status
    target = _accepted(host, status, location)
    if target is None and status in _REDIRECTS and location:
        # Named on the span, because the symptom of a shortener changing where it
        # points is "short links stopped working" on a key with an hour's TTL.
        try:
            rejected = urlsplit(location).hostname or ""
        except ValueError:
            rejected = ""
        trace.get_current_span().set_attribute("shortlink.rejected_host", rejected)
    return (Outcome.RESOLVED if target else Outcome.DEAD), target, status


def _from_cache(host: str, cached: object) -> Optional[tuple[Outcome, Optional[str]]]:
    """What a stored answer means now, or None for a miss.

    A stored target is re-checked against the accepted set rather than handed
    straight to the parser: `_accepted` is pure and free, and without this a
    narrowing of the set would not reach the day of entries already written."""
    if not isinstance(cached, dict):
        return None
    if cached.get("refused"):
        return Outcome.FAILED, None
    if "target" not in cached:
        return None
    target = cached["target"]
    if target is None:
        return Outcome.DEAD, None
    if not isinstance(target, str) or _accepted(host, 302, target) is None:
        return None
    return Outcome.RESOLVED, target


async def resolve(
    host: str, code: str, *, redis: Optional[aioredis.Redis]
) -> tuple[Outcome, Optional[str]]:
    """The link a short code stands for. A resolved target is cached for a day and
    a dead code for an hour; a failure is never cached, so one timeout cannot break
    a working link. With no Redis, every resolve is a request."""
    with _tracer.start_as_current_span("shortlink.resolve") as span:
        span.set_attribute("shortlink.host", host)
        key = _cache_key(host, code)
        stored = _from_cache(host, await cache_get(redis, key))
        if stored is not None:
            span.set_attribute("shortlink.cached", True)
            span.set_attribute("shortlink.outcome", stored[0].value)
            # 0, not absent: a trace filtering on the status must still see these.
            span.set_attribute("shortlink.status", 0)
            return stored
        span.set_attribute("shortlink.cached", False)
        outcome, target, status = await _request(host, code)
        span.set_attribute("shortlink.status", status)
        span.set_attribute("shortlink.outcome", outcome.value)
        if outcome is Outcome.RESOLVED:
            await cache_set(redis, key, {"target": target}, _RESOLVED_TTL_SECS)
        elif outcome is Outcome.DEAD:
            await cache_set(redis, key, {"target": None}, _DEAD_TTL_SECS)
        elif status:
            # A refusal the shortener actually sent (429/5xx), briefly, so a
            # re-paste cannot re-ask at the gate's full rate. A timeout or a
            # network error writes nothing: one blip must not break a working link.
            await cache_set(redis, key, {"refused": True}, _REFUSED_TTL_SECS)
        return outcome, target


async def resolve_needle(
    text: str, *, redis: Optional[aioredis.Redis]
) -> tuple[Optional[ParsedSource], Optional[Outcome]]:
    """What a `-remove` needle leads to, for a caller that keeps the typed text:
    the ids come from the target, while ORIGIN still compares the paste. The parse
    is None when the text names no short link, and when a code did not resolve —
    there is nothing to match by id then, and the outcome says which it was."""
    try:
        source = parse_input(text)
    except UnsupportedSpotifyLinkError:
        return None, None
    short = short_link(source)
    if short is None:
        return None, None
    outcome, target = await resolve(*short, redis=redis)
    if target is None:
        return None, outcome
    try:
        return parse_input(target), outcome
    except UnsupportedSpotifyLinkError:
        # A target -play would refuse names nothing removable either.
        return None, outcome


async def resolve_input(
    user_input: str, *, redis: Optional[aioredis.Redis]
) -> ParsedSource:
    """parse_input, with a short link replaced by the parse of its target. The
    caller keeps the typed text as the ask's origin. An unresolved SoundCloud code
    is parsed as typed, since yt-dlp follows it; an unresolved Spotify code raises
    UnresolvedShortLinkError."""
    source = parse_input(user_input)
    short = short_link(source)
    if short is None:
        return source
    host, code = short
    outcome, target = await resolve(host, code, redis=redis)
    if target is not None:
        return parse_input(target)
    if host in _SPOTIFY_SHORT_HOSTS:
        raise UnresolvedShortLinkError(outcome)
    return source
