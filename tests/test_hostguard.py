"""Which addresses the bot may connect to, and the two places that is enforced."""

import asyncio
import importlib.util
import ipaddress
import socket
import urllib.error
from collections.abc import AsyncIterator, Iterator
from typing import Any, Self

import aiohttp
import pytest
from aiohttp.abc import AbstractResolver, ResolveResult

from src import config, hostguard

_PUBLIC = "93.184.216.34"


class TestIsPublicAddress:
    @pytest.mark.parametrize("address", [_PUBLIC, "8.8.8.8", "2001:4860:4860::8888"])
    def test_routable_unicast_is_public(self, address: str) -> None:
        assert hostguard.is_public_address(ipaddress.ip_address(address))

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",  # loopback
            "0.0.0.0",  # unspecified
            "10.0.0.1",  # RFC 1918
            "172.17.0.1",  # RFC 1918, the docker bridge
            "192.168.1.1",  # RFC 1918
            "169.254.169.254",  # link-local, the cloud metadata endpoint
            "100.64.0.1",  # CGNAT
            "224.0.0.1",  # multicast, which ipaddress does not call private
            "::1",  # IPv6 loopback
            "fd00::1",  # ULA
            "fe80::1",  # IPv6 link-local
        ],
    )
    def test_everything_else_is_refused(self, address: str) -> None:
        assert not hostguard.is_public_address(ipaddress.ip_address(address))

    def test_an_ipv4_mapped_address_is_judged_as_its_ipv4(self) -> None:
        assert not hostguard.is_public_address(ipaddress.ip_address("::ffff:127.0.0.1"))
        assert hostguard.is_public_address(ipaddress.ip_address("::ffff:8.8.8.8"))

    def test_a_nat64_address_is_judged_as_its_embedded_ipv4(self) -> None:
        assert not hostguard.is_public_address(
            ipaddress.ip_address("64:ff9b::a9fe:a9fe")
        )
        assert hostguard.is_public_address(ipaddress.ip_address("64:ff9b::808:808"))


class TestRefusedByGuard:
    """The HTTP stacks wrap a refused connect several layers deep, each in its own
    way, and the user's message depends on finding it."""

    def test_the_error_itself(self) -> None:
        assert hostguard.refused_by_guard(hostguard.BlockedHostError("x"))

    def test_through_an_explicit_cause(self) -> None:
        outer = ConnectionError("Failed to establish a new connection")
        outer.__cause__ = hostguard.BlockedHostError("x")
        assert hostguard.refused_by_guard(outer)

    def test_through_an_implicit_context(self) -> None:
        outer = ConnectionError("Failed to establish a new connection")
        outer.__context__ = hostguard.BlockedHostError("x")
        assert hostguard.refused_by_guard(outer)

    def test_through_yt_dlp_exc_info_and_cause(self) -> None:
        class Inner(Exception):
            cause = hostguard.BlockedHostError("x")

        class Download(Exception):
            exc_info = (Inner, Inner(), None)

        assert hostguard.refused_by_guard(Download())

    def test_through_urllib_reason(self) -> None:
        assert hostguard.refused_by_guard(
            urllib.error.URLError(hostguard.BlockedHostError("x"))
        )

    def test_an_ordinary_connect_failure_is_not_a_refusal(self) -> None:
        assert not hostguard.refused_by_guard(ConnectionRefusedError(61, "refused"))

    def test_a_cycle_ends(self) -> None:
        a, b = ValueError("a"), ValueError("b")
        a.__context__, b.__context__ = b, a
        assert not hostguard.refused_by_guard(a)

    def test_strerror_is_set_for_aiohttp_to_print(self) -> None:
        """ClientConnectorError prints `strerror`, which a one-argument OSError
        leaves None."""
        assert hostguard.BlockedHostError("why").strerror == "why"


@pytest.fixture
def uninstalled_guard() -> Iterator[None]:
    """Install the worker guard for one test and take it off again: it replaces a
    stdlib name process-wide, and a leak would apply it to every later test."""
    saved = socket.getaddrinfo
    yield
    socket.getaddrinfo = saved
    hostguard._worker_exempt = frozenset()


def _answers(*addresses: str) -> Any:
    """A getaddrinfo that answers with `addresses`, whatever it is asked."""
    return lambda *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 80)) for a in addresses
    ]


class TestResolverGuard:
    """The worker half: one wrapper on the call every yt-dlp HTTP backend resolves
    through, so it covers each extractor and each redirect hop."""

    def test_a_private_address_is_refused(self, uninstalled_guard: None) -> None:
        hostguard.install_resolver_guard()
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("127.0.0.1", 9)

    def test_a_public_address_resolves(self, uninstalled_guard: None) -> None:
        hostguard.install_resolver_guard()
        assert socket.getaddrinfo(_PUBLIC, 80)

    def test_the_check_is_on_what_a_name_resolved_to(
        self, uninstalled_guard: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hostguard, "_real_getaddrinfo", _answers("10.1.2.3"))
        hostguard.install_resolver_guard()
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("internal.test", 80)

    def test_one_private_answer_refuses_the_whole_host(
        self, uninstalled_guard: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The connection dials the answers in order, so a public first answer
        does not make the private second one safe."""
        monkeypatch.setattr(
            hostguard, "_real_getaddrinfo", _answers(_PUBLIC, "127.0.0.1")
        )
        hostguard.install_resolver_guard()
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("split.test", 80)

    def test_the_po_token_sidecar_is_exempt(self, uninstalled_guard: None) -> None:
        """Loopback by design, and called by yt-dlp from inside the worker."""
        host, port = config.url_endpoint(config.POT_PROVIDER_URL) or ("", 0)
        hostguard.install_resolver_guard()
        assert socket.getaddrinfo(host, port)

    def test_the_exemption_is_keyed_by_port_not_host(
        self, uninstalled_guard: None
    ) -> None:
        """Exempting the sidecar's host alone would let through every private link
        naming that address on another port."""
        hostguard.install_resolver_guard()
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("127.0.0.1", 4417)

    def test_an_operator_endpoint_is_allowed_and_nothing_beside_it(
        self, uninstalled_guard: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            config, "HOSTGUARD_ALLOW_HOSTS", frozenset({("192.168.1.10", 80)})
        )
        hostguard.install_resolver_guard()
        assert socket.getaddrinfo("192.168.1.10", 80)
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("192.168.1.10", 8080)
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("192.168.1.11", 80)

    def test_an_exemption_matches_any_case_and_a_trailing_dot(
        self, uninstalled_guard: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            config, "HOSTGUARD_ALLOW_HOSTS", frozenset({("nas.lan", 80)})
        )
        monkeypatch.setattr(hostguard, "_real_getaddrinfo", _answers("192.168.1.10"))
        hostguard.install_resolver_guard()
        assert socket.getaddrinfo("NAS.lan.", 80)

    def test_a_port_that_is_not_a_number_is_never_exempt(
        self, uninstalled_guard: None
    ) -> None:
        hostguard.install_resolver_guard()
        with pytest.raises(hostguard.BlockedHostError):
            socket.getaddrinfo("127.0.0.1", "http")

    def test_installing_twice_does_not_stack_wrappers(
        self, uninstalled_guard: None
    ) -> None:
        """A recycled worker re-runs its initializer."""
        hostguard.install_resolver_guard()
        once = socket.getaddrinfo
        hostguard.install_resolver_guard()
        assert socket.getaddrinfo is once

    def test_every_http_backend_yt_dlp_can_use_resolves_through_this_seam(
        self,
    ) -> None:
        """urllib, requests and websockets resolve through socket.getaddrinfo.
        curl_cffi, a yt-dlp extra, resolves inside libcurl and would pass the
        guard by, so installing it has to move the guard first.
        See docs/ARCHITECTURE.md#fetch-host-policy."""
        import yt_dlp.networking.common

        handlers = vars(yt_dlp.networking.common)["_REQUEST_HANDLERS"]
        assert set(handlers) == {"Urllib", "Requests", "Websockets"}
        assert importlib.util.find_spec("curl_cffi") is None


class _Listener:
    """A loopback HTTP server counting connections, so a test can tell a refusal
    from a connection that was made and failed. `redirect_to` turns every answer
    into a 302 there."""

    def __init__(self, redirect_to: str = "") -> None:
        self.connections = 0
        self.redirect_to = redirect_to
        self.port = 0
        self._server: asyncio.Server | None = None

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        await reader.readuntil(b"\r\n\r\n")
        if self.redirect_to:
            head = f"HTTP/1.1 302 Found\r\nLocation: {self.redirect_to}\r\n"
        else:
            head = "HTTP/1.1 200 OK\r\n"
        writer.write(f"{head}Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await writer.drain()
        writer.close()


@pytest.fixture
async def guarded_session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession(connector=hostguard.GuardedConnector()) as session:
        yield session


def _allow(monkeypatch: pytest.MonkeyPatch, *ports: int) -> None:
    monkeypatch.setattr(
        config, "HOSTGUARD_ALLOW_HOSTS", frozenset(("127.0.0.1", p) for p in ports)
    )


class TestGuardedConnector:
    """The parent half, on a real aiohttp session against a real loopback server.
    A refusal must come before the connection: a listener that saw one means the
    request already reached the address."""

    async def test_a_loopback_literal_is_refused_before_connecting(
        self, guarded_session: aiohttp.ClientSession
    ) -> None:
        """aiohttp answers an IP literal without asking its resolver, which is
        why the guard sits on `_resolve_host`."""
        async with _Listener() as listener:
            with pytest.raises(aiohttp.ClientConnectorError) as caught:
                await guarded_session.get(f"http://127.0.0.1:{listener.port}/")
        assert hostguard.refused_by_guard(caught.value)
        assert listener.connections == 0

    async def test_an_allowed_endpoint_connects(
        self, guarded_session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with _Listener() as listener:
            _allow(monkeypatch, listener.port)
            async with guarded_session.get(f"http://127.0.0.1:{listener.port}/") as r:
                assert r.status == 200
        assert listener.connections == 1

    async def test_a_redirect_hop_is_refused_before_connecting(
        self, guarded_session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """aiohttp follows redirects itself, so a media URL on an allowed host can
        answer with any address; each hop passes the same check."""
        async with _Listener() as inner:
            async with _Listener(f"http://127.0.0.1:{inner.port}/x") as outer:
                _allow(monkeypatch, outer.port)
                with pytest.raises(aiohttp.ClientConnectorError) as caught:
                    await guarded_session.get(f"http://127.0.0.1:{outer.port}/")
        assert hostguard.refused_by_guard(caught.value)
        assert (outer.connections, inner.connections) == (1, 0)

    async def test_a_name_resolving_to_a_private_address_is_refused(self) -> None:
        class Internal(AbstractResolver):
            async def resolve(
                self, host: str, port: int = 0, family: Any = socket.AF_INET
            ) -> list[ResolveResult]:
                return [
                    ResolveResult(
                        hostname=host,
                        host="10.0.0.5",
                        port=port,
                        family=socket.AF_INET,
                        proto=0,
                        flags=0,
                    )
                ]

            async def close(self) -> None:
                return None

        connector = hostguard.GuardedConnector(resolver=Internal())
        async with aiohttp.ClientSession(connector=connector) as session:
            with pytest.raises(aiohttp.ClientConnectorError) as caught:
                await session.get("http://nas.test/song.mp3")
        assert hostguard.refused_by_guard(caught.value)

    async def test_the_po_token_sidecar_is_not_exempt_here(
        self, guarded_session: aiohttp.ClientSession
    ) -> None:
        """It mints tokens and is never a media source, so a media URL naming it
        is refused like any other loopback URL."""
        with pytest.raises(aiohttp.ClientConnectorError) as caught:
            await guarded_session.get(config.POT_PROVIDER_URL)
        assert hostguard.refused_by_guard(caught.value)
