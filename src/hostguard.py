"""Which addresses the bot may connect to, and the two places that is enforced.

A pasted link, and every redirect behind it, is fetched by a yt-dlp worker; the
media URL that comes back is fetched by the parent's stream probe and then by
ffmpeg. Both of the first two refuse any address that is not public internet:

* each extraction WORKER calls `install_resolver_guard`, which wraps
  `socket.getaddrinfo`, the one call every yt-dlp HTTP backend resolves through;
* the PARENT's probe session is built on `GuardedConnector`, and a probe it refuses
  is DEAD, so ffmpeg never opens that URL.

See docs/ARCHITECTURE.md#fetch-host-policy.
"""

import errno
import ipaddress
import socket
from collections.abc import Iterable, Sequence
from typing import Any, Final, Optional, Union

import aiohttp
from aiohttp.abc import ResolveResult
from aiohttp.tracing import Trace

from src import config

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

# NAT64's well-known prefix carries an IPv4 address in its low 32 bits.
_NAT64: Final = ipaddress.IPv6Network("64:ff9b::/96")

# Shown to the user, so it names no address: a name the user typed can resolve to
# one inside the bot's network.
REFUSAL: Final[str] = (
    "That link leads to a private or local network address, so I won't open it."
)


class BlockedHostError(OSError):
    """A connection the host policy refused. An OSError, so each HTTP stack reports
    it as the failed connection it is; built with an errno so `strerror` is set,
    which is the part of it aiohttp's ClientConnectorError prints."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(errno.EACCES, reason)


def is_public_address(ip: IPAddress) -> bool:
    """True only for a globally routable unicast address. `is_global` already judges
    an IPv4-mapped address by its IPv4 half; a NAT64 one it calls global whatever it
    carries, so that is unwrapped here."""
    if isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def _is_exempt(host: Any, port: Any, exempt: frozenset[tuple[str, int]]) -> bool:
    """Whether this exact (host, port) is exempt. A port that is not a number (a
    service name, or None) matches nothing."""
    if not isinstance(host, str):
        return False
    try:
        return (host.rstrip(".").lower(), int(port)) in exempt
    except TypeError, ValueError:
        return False


def _check(host: Any, addresses: Iterable[str]) -> None:
    """Raise BlockedHostError unless EVERY address is public. One private answer
    refuses the host: which address gets dialled is not this check's to choose."""
    for address in addresses:
        try:
            public = is_public_address(ipaddress.ip_address(address))
        except ValueError:
            public = False
        if not public:
            raise BlockedHostError(f"refused {host}: {address} is not a public address")


def refused_by_guard(error: BaseException) -> bool:
    """Whether `error`, or anything it was raised from, is a BlockedHostError. Walks
    the links the HTTP stacks wrap a connect failure in: the exception chain,
    yt-dlp's `exc_info` and `cause`, and urllib's `reason`."""
    seen: set[int] = set()
    pending: list[Any] = [error]
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        if isinstance(current, BlockedHostError):
            return True
        seen.add(id(current))
        exc_info = getattr(current, "exc_info", None)
        pending += [
            current.__cause__,
            current.__context__,
            getattr(current, "cause", None),
            getattr(current, "reason", None),
            exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) == 3 else None,
        ]
    return False


# ── Worker side ───────────────────────────────────────────────────────────────

_real_getaddrinfo = socket.getaddrinfo
_worker_exempt: frozenset[tuple[str, int]] = frozenset()


def _guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
    infos = _real_getaddrinfo(host, port, *args, **kwargs)
    if not _is_exempt(host, port, _worker_exempt):
        _check(host, (str(sockaddr[0]) for *_, sockaddr in infos))
    return infos


def install_resolver_guard() -> None:
    """Refuse this process's connections to addresses that are not public, by
    wrapping `socket.getaddrinfo`: urllib, requests and websockets all resolve
    through it, so it covers every extractor and every redirect hop yt-dlp follows.
    The check is on the addresses this call returns, which are the ones the
    connection then dials.

    Exempt: the operator's HOSTGUARD_ALLOW_HOSTS and the PO-token sidecar, which is
    loopback by design. Idempotent, since a recycled worker re-runs its initializer.
    """
    global _worker_exempt
    sidecar = config.url_endpoint(config.POT_PROVIDER_URL)
    _worker_exempt = config.HOSTGUARD_ALLOW_HOSTS | (
        {sidecar} if sidecar is not None else set()
    )
    socket.getaddrinfo = _guarded_getaddrinfo


# ── Parent side ───────────────────────────────────────────────────────────────


class GuardedConnector(aiohttp.TCPConnector):
    """A TCPConnector that refuses a host resolving to an address that is not
    public, unless the operator allowed that (host, port). `_resolve_host` is the
    one method every request and every redirect hop passes through, an IP literal
    included: aiohttp answers a literal there without calling its resolver.

    The PO-token sidecar is NOT exempt here: it mints tokens and is never a media
    source, so a media URL naming it is refused like any other loopback URL."""

    async def _resolve_host(
        self, host: str, port: int, traces: Optional[Sequence[Trace]] = None
    ) -> list[ResolveResult]:
        hosts = await super()._resolve_host(host, port, traces=traces)
        if not _is_exempt(host, port, config.HOSTGUARD_ALLOW_HOSTS):
            _check(host, (entry["host"] for entry in hosts))
        return hosts
