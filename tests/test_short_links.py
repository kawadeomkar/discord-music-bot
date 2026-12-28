"""Tests for src/short_links.py — resolving a short link before -play parses it."""

import asyncio
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import orjson
import pytest
from redis.asyncio import Redis

import src.short_links as short_links
from src import config
from src.guild_queue import RemoveMode, remove_matcher
from src.short_links import (
    Outcome,
    UnresolvedShortLinkError,
    resolve,
    resolve_input,
    short_link,
)
from src.sources import (
    SoundcloudSource,
    SpotifySource,
    SourceType,
    UnsupportedSpotifyLinkError,
    URLSource,
    YTSource,
    parse_input,
)
from src.youtube import QueueObject

_TRACK = "4uLU6hMCjMI75M1A2tKUQC"
_SPOTIFY_TARGET = f"https://open.spotify.com/track/{_TRACK}?si=abc"
_SOUNDCLOUD_TARGET = (
    "https://soundcloud.com/artist/track-name?si=x&utm_source=clipboard"
)


def _session(status: int = 307, location: Optional[str] = _SPOTIFY_TARGET) -> MagicMock:
    """A session whose one GET answers `status` with `location`."""
    response = MagicMock()
    response.status = status
    response.headers = {} if location is None else {"Location": location}
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    return session


def _failing_session(error: BaseException) -> MagicMock:
    session = MagicMock()
    session.get.side_effect = error
    return session


async def _cached(redis: Redis, key: str) -> Any:
    raw = await redis.get(key)
    return None if raw is None else orjson.loads(raw)


class TestShortLink:
    """Only an allowlisted host with a lone code is a short link, as the parser
    reads it."""

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("https://spotify.link/AbCdEfGhIjK", ("spotify.link", "AbCdEfGhIjK")),
            ("spotify.link/AbCdEfGhIjK?si=x", ("spotify.link", "AbCdEfGhIjK")),
            ("<https://SPOTIFY.LINK/AbCdEfGhIjK>", ("spotify.link", "AbCdEfGhIjK")),
            ("https://spotify.app.link/xYz123/", ("spotify.app.link", "xYz123")),
            ("https://on.soundcloud.com/AbC12", ("on.soundcloud.com", "AbC12")),
        ],
    )
    def test_short_links(self, text: str, expected: tuple[str, str]) -> None:
        assert short_link(parse_input(text)) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "https://bit.ly/AbCdEf",
            "https://vm.tiktok.com/ZMabc/",
            "https://link.tospotify.com/AbCdEf",
            "https://evil.spotify.link.example.com/AbCdEf",
            "https://spotify.link/",
            "https://spotify.link/a/b",
            "https://spotify.link/abc-def",
            "https://spotify.link/" + "a" * 33,
            f"https://open.spotify.com/track/{_TRACK}",
            "spotify.link AbCdEf",
            "never gonna give you up",
        ],
    )
    def test_everything_else_is_not(self, text: str) -> None:
        assert short_link(parse_input(text)) is None


class TestResolve:
    @pytest.mark.parametrize(
        "host,status,location",
        [
            ("spotify.link", 307, _SPOTIFY_TARGET),
            ("spotify.app.link", 302, _SPOTIFY_TARGET),
            ("on.soundcloud.com", 302, _SOUNDCLOUD_TARGET),
            ("on.soundcloud.com", 301, "https://m.soundcloud.com/artist/track"),
        ],
    )
    async def test_a_redirect_to_an_accepted_host_resolves(
        self, host: str, status: int, location: str
    ) -> None:
        with patch.object(
            short_links, "_get_session", return_value=_session(status, location)
        ):
            assert await resolve(host, "AbC12", redis=None) == (
                Outcome.RESOLVED,
                location,
            )

    async def test_one_get_of_the_rebuilt_link_never_follows_the_redirect(self) -> None:
        """Following it would request whatever host the shortener names, from the
        bot's network. The target is built from the code alone."""
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            await resolve("spotify.link", "AbC12", redis=None)
        assert session.get.call_count == 1
        call = session.get.call_args
        assert call.args == ("https://spotify.link/AbC12",)
        assert call.kwargs["allow_redirects"] is False
        # Per request, not on the session: the session outlives a knob change.
        assert call.kwargs["timeout"].total == config.short_link_timeout_secs()

    @pytest.mark.parametrize(
        "status,location",
        [
            (307, "https://evil.example.com/track/x"),
            (307, "https://open.spotify.com.evil.example.com/track/x"),
            (307, f"http://open.spotify.com/track/{_TRACK}"),
            (307, f"https://open.spotify.com:8443/track/{_TRACK}"),
            (307, f"https://user@open.spotify.com/track/{_TRACK}"),
            (307, f"/track/{_TRACK}"),
            # A host with no path: `parse_input` calls that a search, so playing it
            # would play whatever YouTube returns for the URL text.
            (307, "https://open.spotify.com"),
            (307, "https://open.spotify.com/"),
            (307, "https://open.spotify.com#x"),
            (307, "https://soundcloud.com"),
            # A registrable host the target set must not admit by prefix.
            (307, f"https://notopen.spotify.com/track/{_TRACK}"),
            (307, "https://open.spotify.com/track/" + "a" * 2048),
            # A Location urlsplit refuses: dead, like any other refused target.
            (307, f"https://[open.spotify.com/track/{_TRACK}"),
            (307, f"https://[::1/track/{_TRACK}"),
            # Whitespace ends a link, so `parse_input` reads the target as a search
            # for its whole text.
            (307, f"https://open.spotify.com/track/{_TRACK} and more"),
            (307, f"https://open.spotify.com/track/{_TRACK}\tx"),
            (307, f"https://open.spotify.com/track/{_TRACK}\n"),
            # Nor is a control or invisible character part of any link a shortener
            # sends; a SoundCloud parse would carry it to yt-dlp.
            (307, f"https://open.spotify.com/track/{_TRACK}\x01"),
            (307, f"https://open.spotify.com/track/{_TRACK}\u200b"),
            (307, None),
            (200, _SPOTIFY_TARGET),
            (200, None),
            (404, None),
        ],
    )
    async def test_any_other_answer_is_dead(
        self, status: int, location: Optional[str]
    ) -> None:
        with patch.object(
            short_links, "_get_session", return_value=_session(status, location)
        ):
            assert await resolve("spotify.link", "AbC12", redis=None) == (
                Outcome.DEAD,
                None,
            )

    async def test_a_wait_for_the_gate_is_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The request carried a timeout and the wait for a slot did not, so a burst
        of pastes could hold a `-play` open — typing indicator and nothing else —
        for as long as every resolve ahead of it took."""
        config.short_link_timeout_secs.set_override(0.5)
        monkeypatch.setattr(short_links, "_resolve_slot", lambda: asyncio.Semaphore(0))
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve("spotify.link", "AbC12", redis=None) == (
                Outcome.FAILED,
                None,
            )
        session.get.assert_not_called()

    async def test_a_rejected_target_names_its_host_on_the_span(self) -> None:
        """Otherwise a shortener changing where it points reads as "short links
        stopped working", on a key whose hour-long TTL hides it from the next try."""
        location = "https://open.spotify.com.evil.example.com/track/x"
        with (
            patch.object(
                short_links, "_get_session", return_value=_session(302, location)
            ),
            patch("src.short_links.trace.get_current_span") as current,
        ):
            assert await resolve("spotify.link", "AbC12", redis=None) == (
                Outcome.DEAD,
                None,
            )
        recorded = {
            c.args[0]: c.args[1]
            for c in current.return_value.set_attribute.call_args_list
        }
        assert recorded["shortlink.rejected_host"] == (
            "open.spotify.com.evil.example.com"
        )

    @pytest.mark.parametrize("host", ["spotify.com", "play.spotify.com"])
    async def test_every_spelling_the_parser_plays_is_an_accepted_target(
        self, host: str
    ) -> None:
        """A target this refuses is answered "that link doesn't lead to a song", so
        refusing a host the bot plays from a paste answered wrongly."""
        location = f"https://{host}/track/{_TRACK}"
        with patch.object(
            short_links, "_get_session", return_value=_session(302, location)
        ):
            assert await resolve("spotify.link", "AbC12", redis=None) == (
                Outcome.RESOLVED,
                location,
            )

    async def test_a_soundcloud_code_may_not_redirect_to_spotify(self) -> None:
        """Each shortener has its own targets."""
        with patch.object(
            short_links, "_get_session", return_value=_session(302, _SPOTIFY_TARGET)
        ):
            assert await resolve("on.soundcloud.com", "AbC12", redis=None) == (
                Outcome.DEAD,
                None,
            )

    @pytest.mark.parametrize(
        "make_session",
        [
            lambda: _failing_session(TimeoutError()),
            lambda: _failing_session(aiohttp.ClientConnectionError("reset")),
            lambda: _session(503, None),
            lambda: _session(429, None),
        ],
        ids=["timeout", "reset", "5xx", "429"],
    )
    async def test_no_answer_is_a_failure(self, make_session: Any) -> None:
        with patch.object(short_links, "_get_session", return_value=make_session()):
            assert await resolve("spotify.link", "AbC12", redis=None) == (
                Outcome.FAILED,
                None,
            )


class TestResolveCache:
    async def test_a_resolved_code_is_cached_for_a_day(self, fake_redis: Redis) -> None:
        with patch.object(short_links, "_get_session", return_value=_session()):
            await resolve("spotify.link", "AbC12", redis=fake_redis)
        key = "shortlink:v1:spotify.link/AbC12"
        assert await _cached(fake_redis, key) == {"target": _SPOTIFY_TARGET}
        assert 24 * 3600 - 5 < await fake_redis.ttl(key) <= 24 * 3600

    async def test_a_dead_code_is_cached_for_an_hour(self, fake_redis: Redis) -> None:
        with patch.object(
            short_links, "_get_session", return_value=_session(200, None)
        ):
            await resolve("spotify.link", "AbC12", redis=fake_redis)
        key = "shortlink:v1:spotify.link/AbC12"
        assert await _cached(fake_redis, key) == {"target": None}
        assert 3600 - 5 < await fake_redis.ttl(key) <= 3600

    @pytest.mark.parametrize(
        "make_session",
        [
            lambda: _failing_session(TimeoutError()),
            lambda: _failing_session(OSError("no route")),
        ],
        ids=["timeout", "network"],
    )
    async def test_an_answerless_failure_is_never_cached(
        self, fake_redis: Redis, make_session: Any
    ) -> None:
        """One timeout must not break a working short link for an hour. Nothing
        answered, so there is nothing to record."""
        with patch.object(short_links, "_get_session", return_value=make_session()):
            await resolve("spotify.link", "AbC12", redis=fake_redis)
        assert await fake_redis.keys("shortlink:*") == []

    @pytest.mark.parametrize("status", [429, 503])
    async def test_a_refusal_is_cached_briefly(
        self, fake_redis: Redis, status: int
    ) -> None:
        """A 429 is the one answer that means stop asking, and a 5xx reads the
        same. A minute, not the dead code's hour: the shortener is expected back,
        and the gate is what the next re-paste would arrive at."""
        key = "shortlink:v1:spotify.link/AbC12"
        with patch.object(
            short_links, "_get_session", return_value=_session(status, None)
        ):
            assert await resolve("spotify.link", "AbC12", redis=fake_redis) == (
                Outcome.FAILED,
                None,
            )
        assert await _cached(fake_redis, key) == {"refused": True}
        assert 60 - 5 < await fake_redis.ttl(key) <= 60

    async def test_a_cached_refusal_asks_nobody(self, fake_redis: Redis) -> None:
        """What the marker is for: the next paste of the same code inside the
        minute makes no request at all."""
        await fake_redis.set(
            "shortlink:v1:spotify.link/AbC12", orjson.dumps({"refused": True})
        )
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve("spotify.link", "AbC12", redis=fake_redis) == (
                Outcome.FAILED,
                None,
            )
        session.get.assert_not_called()

    @pytest.mark.parametrize(
        "stored",
        [
            "https://evil.example.com/track/x",
            f"https://open.spotify.com/track/{_TRACK} and more",
        ],
    )
    async def test_a_stored_target_the_allowlist_no_longer_takes_is_a_miss(
        self, fake_redis: Redis, stored: str
    ) -> None:
        """A day of entries outlives a narrowing of the accepted set, and the key
        version is not what should have to carry that: the stored target is
        re-checked, so a withdrawn host is re-requested rather than played."""
        await fake_redis.set(
            "shortlink:v1:spotify.link/AbC12",
            orjson.dumps({"target": stored}),
        )
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve("spotify.link", "AbC12", redis=fake_redis) == (
                Outcome.RESOLVED,
                _SPOTIFY_TARGET,
            )
        session.get.assert_called_once()

    @pytest.mark.parametrize(
        "stored,expected",
        [
            ({"target": _SPOTIFY_TARGET}, (Outcome.RESOLVED, _SPOTIFY_TARGET)),
            ({"target": None}, (Outcome.DEAD, None)),
        ],
    )
    async def test_a_cache_hit_makes_no_request(
        self,
        fake_redis: Redis,
        stored: dict[str, Any],
        expected: tuple[Outcome, Optional[str]],
    ) -> None:
        await fake_redis.set("shortlink:v1:spotify.link/AbC12", orjson.dumps(stored))
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve("spotify.link", "AbC12", redis=fake_redis) == expected
        session.get.assert_not_called()

    async def test_the_code_keeps_its_case_in_the_key(self, fake_redis: Redis) -> None:
        await fake_redis.set(
            "shortlink:v1:spotify.link/abc12", orjson.dumps({"target": _SPOTIFY_TARGET})
        )
        session = _session(200, None)
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve("spotify.link", "AbC12", redis=fake_redis) == (
                Outcome.DEAD,
                None,
            )
        session.get.assert_called_once()

    async def test_without_redis_every_resolve_is_a_request(self) -> None:
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            for _ in range(2):
                assert await resolve("spotify.link", "AbC12", redis=None) == (
                    Outcome.RESOLVED,
                    _SPOTIFY_TARGET,
                )
        assert session.get.call_count == 2


class TestResolveConcurrency:
    async def test_at_most_four_resolves_run_at_once(self) -> None:
        """A pasted burst of short links cannot fan out into a burst of requests."""
        inside = 0
        peak = 0
        release = asyncio.Event()

        async def _enter(*_a: Any) -> MagicMock:
            nonlocal inside, peak
            inside += 1
            peak = max(peak, inside)
            await release.wait()
            inside -= 1
            response = MagicMock()
            response.status = 200
            response.headers = {}
            return response

        session = MagicMock()
        session.get.return_value.__aenter__ = _enter
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch.object(short_links, "_get_session", return_value=session):
            tasks = [
                asyncio.create_task(resolve("spotify.link", f"code{i}", redis=None))
                for i in range(6)
            ]
            for _ in range(20):
                await asyncio.sleep(0)
            assert peak == 4
            release.set()
            await asyncio.gather(*tasks)
        assert peak == 4


class TestResolveInput:
    async def test_a_spotify_short_link_is_parsed_as_its_target(self) -> None:
        with patch.object(short_links, "_get_session", return_value=_session()):
            source = await resolve_input("https://spotify.link/AbCdEfGhIjK", redis=None)
        assert source == SpotifySource(type=SourceType.TRACK, id=_TRACK)

    async def test_a_soundcloud_short_link_is_parsed_as_its_target(self) -> None:
        with patch.object(
            short_links, "_get_session", return_value=_session(302, _SOUNDCLOUD_TARGET)
        ):
            source = await resolve_input("on.soundcloud.com/AbC12", redis=None)
        assert source == SoundcloudSource(url=_SOUNDCLOUD_TARGET, process=True)

    @pytest.mark.parametrize(
        "text",
        [
            "https://bit.ly/AbCdEf",
            "https://example.com/AbCdEf",
            f"https://open.spotify.com/track/{_TRACK}",
            "never gonna give you up",
        ],
    )
    async def test_anything_else_never_reaches_the_session(self, text: str) -> None:
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            assert await resolve_input(text, redis=None) == parse_input(text)
        session.get.assert_not_called()

    @pytest.mark.parametrize(
        "make_session",
        [lambda: _session(200, None), lambda: _failing_session(TimeoutError())],
        ids=["dead", "timeout"],
    )
    async def test_an_unresolved_soundcloud_code_goes_to_yt_dlp_as_typed(
        self, make_session: Any
    ) -> None:
        """yt-dlp's SoundCloud extractor follows the redirect itself."""
        with patch.object(short_links, "_get_session", return_value=make_session()):
            source = await resolve_input("https://on.soundcloud.com/AbC12", redis=None)
        assert isinstance(source, YTSource)
        assert (source.stype, source.url) == (
            URLSource.OTHER,
            "https://on.soundcloud.com/AbC12",
        )

    @pytest.mark.parametrize(
        "make_session,outcome,wording",
        [
            (
                lambda: _session(200, None),
                Outcome.DEAD,
                "doesn't lead to a song or playlist",
            ),
            (lambda: _failing_session(TimeoutError()), Outcome.FAILED, "just now"),
        ],
        ids=["dead", "timeout"],
    )
    async def test_an_unresolved_spotify_code_fails_the_command(
        self, make_session: Any, outcome: Outcome, wording: str
    ) -> None:
        """yt-dlp cannot play a Spotify link, so handing it on would fail later and
        say less."""
        with patch.object(short_links, "_get_session", return_value=make_session()):
            with pytest.raises(UnresolvedShortLinkError) as raised:
                await resolve_input("https://spotify.link/AbCdEfGhIjK", redis=None)
        assert raised.value.outcome is outcome
        assert wording in raised.value.user_message
        assert not isinstance(raised.value, ValueError)

    async def test_a_short_link_is_judged_as_the_link_it_leads_to(self) -> None:
        """The target is parsed as if it had been typed, so an album short link
        queues the album."""
        album = "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"
        with patch.object(
            short_links, "_get_session", return_value=_session(307, album)
        ):
            source = await resolve_input("https://spotify.link/AbCdEfGhIjK", redis=None)
        assert source == SpotifySource(
            type=SourceType.ALBUM, id="4aawyAB9vmqN3uQ7FjRGTy"
        )

    async def test_a_short_link_to_a_refused_kind_is_refused_the_same_way(
        self,
    ) -> None:
        """An artist page is not playable however it was reached, and the refusal
        names what the link pointed at rather than the shortener."""
        artist = "https://open.spotify.com/artist/0TnOYISbd1XYRBk9myaseg"
        with patch.object(
            short_links, "_get_session", return_value=_session(307, artist)
        ):
            with pytest.raises(UnsupportedSpotifyLinkError, match="artist"):
                await resolve_input("https://spotify.link/AbCdEfGhIjK", redis=None)

    def test_a_re_paste_of_the_short_link_matches_at_origin(self) -> None:
        """The queued song keeps the short link as typed, so the same paste removes
        it."""
        typed = "https://spotify.link/AbCdEfGhIjK"
        item = QueueObject(
            webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            title="Song",
            requester=MagicMock(),
            user_input=typed,
        )
        assert remove_matcher(typed).tier_of(item) is RemoveMode.ORIGIN


class TestResolveNeedle:
    """What `-remove` asks for: the target's parse, with the typed text left to
    the caller — ORIGIN matches the paste, the ids match the song."""

    async def test_a_short_link_needle_names_what_it_leads_to(self) -> None:
        with patch.object(short_links, "_get_session", return_value=_session()):
            target, outcome = await short_links.resolve_needle(
                "https://spotify.link/AbCdEfGhIjK", redis=None
            )
        assert target == SpotifySource(type=SourceType.TRACK, id=_TRACK)
        assert outcome is short_links.Outcome.RESOLVED

    async def test_a_needle_that_is_no_short_link_resolves_nothing(self) -> None:
        """Every ordinary `-remove` runs through here, so a plain link or a search
        must not reach the session at all."""
        session = _session()
        with patch.object(short_links, "_get_session", return_value=session):
            for text in (f"https://open.spotify.com/track/{_TRACK}", "never gonna"):
                assert await short_links.resolve_needle(text, redis=None) == (
                    None,
                    None,
                )
        session.get.assert_not_called()

    @pytest.mark.parametrize(
        "session, outcome",
        [
            (_session(200, None), short_links.Outcome.DEAD),
            (_failing_session(TimeoutError()), short_links.Outcome.FAILED),
        ],
        ids=["dead", "failed"],
    )
    async def test_an_unresolved_code_names_nothing_and_says_which(
        self, session: MagicMock, outcome: short_links.Outcome
    ) -> None:
        """No target means nothing to match by id. `-remove` still runs ORIGIN on
        the typed text, and the reply reads the outcome to say why."""
        with patch.object(short_links, "_get_session", return_value=session):
            target, got = await short_links.resolve_needle(
                "https://spotify.link/AbCdEfGhIjK", redis=None
            )
        assert (target, got) == (None, outcome)

    async def test_a_soundcloud_code_to_the_phone_host_names_the_track(self) -> None:
        """on.soundcloud.com sends a phone to m.soundcloud.com, and the needle
        must name the track the soundcloud.com link queued."""
        mobile = "https://m.soundcloud.com/Artist/Track-Name"
        with patch.object(
            short_links, "_get_session", return_value=_session(302, mobile)
        ):
            target, _ = await short_links.resolve_needle(
                "https://on.soundcloud.com/AbC12", redis=None
            )
        queued = QueueObject(
            webpage_url="https://soundcloud.com/artist/track-name",
            title="Track",
            requester=MagicMock(),
            user_input="https://soundcloud.com/artist/track-name",
            source_id="artist/track-name",
        )
        needle = remove_matcher("https://on.soundcloud.com/AbC12", target=target)
        assert needle.tier_of(queued) is RemoveMode.ITEM

    async def test_a_target_the_parser_refuses_names_nothing(self) -> None:
        artist = "https://open.spotify.com/artist/0TnOYISbd1XYRBk9myaseg"
        with patch.object(
            short_links, "_get_session", return_value=_session(307, artist)
        ):
            target, outcome = await short_links.resolve_needle(
                "https://spotify.link/AbCdEfGhIjK", redis=None
            )
        assert target is None
        assert outcome is short_links.Outcome.RESOLVED


class TestSession:
    async def test_the_session_keeps_no_cookies(self) -> None:
        session = short_links._get_session()
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert short_links._get_session() is session

    async def test_a_closed_session_is_never_rebuilt(self) -> None:
        session = short_links._get_session()
        await short_links.close_session()
        assert session.closed
        with pytest.raises(short_links.ShortLinkSessionClosed):
            short_links._get_session()
        await short_links.close_session()

    async def test_a_resolve_after_close_is_a_failure(self) -> None:
        await short_links.close_session()
        assert await resolve("spotify.link", "AbC12", redis=None) == (
            Outcome.FAILED,
            None,
        )
