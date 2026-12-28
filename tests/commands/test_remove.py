"""Tests for `-remove` (src/commands/remove.py) and its label helpers."""

import logging
from collections.abc import Callable
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from src.guild_queue import RemoveMode, RemoveNeedle, RemoveOutcome, item_label
from src.musicbot import MusicBot
from src.musicplayer import MusicPlayer
from src.commands._common import echo
from src.util import EMBED_FIELD_LIMIT
from src.queue_item import QueueObject
from tests.helpers import command_callback, mocked, recording_span, unresolved


@pytest.fixture
def span() -> Any:
    with recording_span() as current:
        yield current


def _removed_song(n: int, query_source: str = "") -> QueueObject:
    """A stand-in for what queue_remove hands back — the reply reads query_source
    off these to name how it matched."""
    return QueueObject(
        webpage_url=f"https://yt.com/v={n}",
        title=f"Song {n}",
        requester=MagicMock(),
        query_source=query_source,
    )


class TestEchoIsSafeInAnEmbed:
    """`-remove`'s argument is user text echoed back into an embed, and Discord
    renders markdown in descriptions and field values. Escaping it is not
    cosmetic: unescaped, any member can make the bot post a styled masked link
    under its own name, with no queue state required."""

    def test_a_masked_link_cannot_form(self) -> None:
        """Asserted on the OUTCOME, not on the escape: what matters is that no
        `](` pair survives to pick a link's label and destination. Escaping alone
        does not cover it — brackets are not in escape_markdown's set."""
        attack = "[Free Discord Nitro](https://evil.example/phish)"
        out = echo(attack)
        assert "[" not in out and "]" not in out

    def test_markdown_riding_behind_a_url_is_neutralized(self) -> None:
        """escape_markdown defaults to ignore_links=True, which passes any http(s)
        URL through UNTOUCHED — so an attack prefixed with a bare link reaches the
        embed verbatim unless safe_label overrides that default."""
        attack = "https://x.com/`[FREE NITRO](https://evil.example/phish)"
        out = echo(attack)
        assert "[" not in out and "]" not in out
        assert "`" not in out

    def test_emphasis_behind_a_url_is_escaped(self) -> None:
        """What `ignore_links=False` still buys, now that the brackets are
        neutralized outright: escape_markdown's URL exemption covers the WHOLE
        token, so emphasis after a scheme renders styled unless the flag is off.
        Pinned separately because the masked-link tests above pass either way."""
        out = echo("https://x.com/**bold**_em_")
        assert "\\*\\*" in out
        assert "\\_" in out

    def test_a_backtick_cannot_close_the_code_span(self) -> None:
        """Two call sites wrap this in a code span, and Discord gives a backslash
        NO meaning inside one — so an ESCAPED backtick still closes the span and
        renders everything after it. The backtick has to go, not be escaped."""
        out = echo("foo` **bold** `bar")
        assert "`" not in out
        assert "\\*\\*" in out

    def test_control_characters_cannot_end_the_line_early(self) -> None:
        """A control character truncates the rendered line, hiding whatever the
        needle put after it."""
        assert echo("a\x00b\x1fc\x7fd") == "a b c d"

    def test_the_echo_is_bounded_well_inside_the_field_cap(self) -> None:
        """Discord 400s the whole send past 1024 chars in a field value, and
        escaping can double the length. The removal has already committed by then,
        so the user sees "Command failed" for a removal that happened. `*`, not
        `x`: escaping leaves `x` alone and would not exercise the doubling."""
        assert len(echo("*" * 5000)) <= 1024

    def test_an_ordinary_needle_is_unchanged_apart_from_the_span(self) -> None:
        assert echo("never gonna give you up") == "never gonna give you up"


def _songs_field(mock_ctx: MagicMock) -> str:
    """The assembled reply's Songs field."""
    fields = list(mock_ctx.send.await_args_list[0][1]["embed"].fields)
    return next(f.value for f in fields if f.name == "Songs")


async def _run_remove(
    music_bot: MusicBot,
    mock_ctx: MagicMock,
    *,
    removed: list[QueueObject],
    positions: list[int],
) -> None:
    """Drive -remove through the cog wrapper over a stubbed removal outcome."""
    mp = MagicMock()
    mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
    mp.queue_remove = AsyncMock(
        return_value=RemoveOutcome(
            removed=removed, positions=positions, mode=RemoveMode.ITEM
        )
    )
    mp.wait_for_restore = AsyncMock(return_value=True)
    mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
    music_bot.get_mp = MagicMock(return_value=mp)
    await command_callback(MusicBot.remove)(
        music_bot, mock_ctx, needle="https://yt.com/v=0"
    )


class TestTheSongsFieldNamesItemsAsClearDoes:
    """The Songs field exists because one argument can take out a whole playlist
    and there is no undo, so it has to name what went in the words the user will
    see again from -clear. Both read item_label; a second spelling here is how the
    two commands drifted apart, naming one track two ways."""

    async def test_a_queued_spotify_track_is_named_by_its_title(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        track = unresolved(
            "DNA. Kendrick Lamar", title="DNA.", uploader="Kendrick Lamar"
        )
        await _run_remove(music_bot, mock_ctx, removed=[track], positions=[3])
        songs = _songs_field(mock_ctx)
        assert item_label(track) == "DNA."
        assert songs == "1: DNA."
        assert "Kendrick Lamar" not in songs

    async def test_a_search_with_no_title_still_falls_back_to_its_term(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        item = unresolved("Artist - Song", title="")
        await _run_remove(music_bot, mock_ctx, removed=[item], positions=[1])
        assert item_label(item) == "Artist - Song"
        assert _songs_field(mock_ctx) == "1: Artist - Song"


class TestRemoveReplyStaysInsideDiscordsCaps:
    """Every field of the `-remove` reply is built from a list the USER sizes —
    the removed songs and their positions — and the send happens AFTER
    queue_remove() has already mutated memory and Redis. So an over-length field
    is not cosmetic: Discord 400s the whole send, `_command_error` reports
    "Command failed", and the user is told nothing happened to a queue that has
    already been irreversibly changed. Asserted on the ASSEMBLED embed, since ten
    individually-capped echoes still share one field."""

    @staticmethod
    def _fields(mock_ctx: MagicMock) -> list[discord.embeds.EmbedProxy]:
        return list(mock_ctx.send.await_args_list[0][1]["embed"].fields)

    async def _run(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        *,
        removed: list[QueueObject],
        positions: list[int],
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=removed, positions=positions, mode=RemoveMode.ITEM
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)
        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/v=0"
        )

    async def test_ten_long_titles_fit_the_songs_field(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """99 characters is INSIDE YouTube's own 100-char title limit, so ten
        ordinary songs overflow the 1024-char field with no crafted content."""
        songs: list[QueueObject] = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title="A" * 99,
                requester=MagicMock(),
            )
            for i in range(10)
        ]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 11))
        )
        for field in self._fields(mock_ctx):
            assert len(field.value or "") <= EMBED_FIELD_LIMIT, field.name

    async def test_a_markdown_heavy_title_cannot_blow_the_field(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Escaping roughly doubles a title of pure markdown characters, which is
        the shape a hostile uploader picks."""
        songs: list[QueueObject] = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title="*" * 200,
                requester=MagicMock(),
            )
            for i in range(10)
        ]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 11))
        )
        for field in self._fields(mock_ctx):
            assert len(field.value or "") <= EMBED_FIELD_LIMIT, field.name

    def _songs_field(self, mock_ctx: MagicMock) -> str:
        return next(f.value or "" for f in self._fields(mock_ctx) if f.name == "Songs")

    async def test_more_songs_than_the_list_shows_ends_in_the_mark(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """queue_message marks a cut only when handed more rows than it renders."""
        songs: list[QueueObject] = [_removed_song(i) for i in range(25)]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 26))
        )
        songs_field = self._songs_field(mock_ctx)
        assert songs_field.endswith("...")
        assert songs_field.count("\n") == 10

    async def test_ten_songs_are_listed_without_the_mark(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        songs: list[QueueObject] = [_removed_song(i) for i in range(10)]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 11))
        )
        assert not self._songs_field(mock_ctx).endswith("...")

    async def test_a_playlists_worth_of_positions_fits(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """One `-remove <playlist link>` drops every track the link added. A raw
        join passes 1024 characters at 227 positions — well inside what a real
        playlist holds."""
        songs: list[QueueObject] = [_removed_song(i) for i in range(240)]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 241))
        )
        fields = {f.name: f.value or "" for f in self._fields(mock_ctx)}
        positions_field = next(v for k, v in fields.items() if k and "removed" in k)
        assert len(positions_field) <= EMBED_FIELD_LIMIT
        # The count is still honest about what went, even though the list is cut.
        assert "180 more" in positions_field

    async def test_the_whole_embed_stays_under_the_total_cap(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Discord caps an embed at 6000 characters across every part, so three
        fields each legal on their own can still fail together."""
        songs: list[QueueObject] = [
            QueueObject(
                webpage_url=f"https://yt.com/v={i}",
                title="*" * 200,
                requester=MagicMock(),
            )
            for i in range(240)
        ]
        await self._run(
            music_bot, mock_ctx, removed=songs, positions=list(range(1, 241))
        )
        assert len(mock_ctx.send.await_args_list[0][1]["embed"]) <= 6000


class TestRemoveCommand:
    async def test_a_failure_becomes_a_command_error(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Every other command wraps its body; -remove was the one that did not, so
        a raise escaped to discord.py's generic handler — logged server-side, and
        answered with nothing the user could act on or quote. _command_error is
        what renders the embed and puts the trace id in its footer."""
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(side_effect=RuntimeError("queue exploded"))
        mp.wait_for_restore = AsyncMock(return_value=True)
        music_bot.get_mp = MagicMock(return_value=mp)
        music_bot._command_error = AsyncMock()

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        music_bot._command_error.assert_awaited_once()
        recorded = mocked(music_bot._command_error).await_args
        assert recorded is not None
        # The real exception, not one manufactured by the handler — that is what
        # puts a usable type and message in the log and on the span.
        assert isinstance(recorded.args[1], RuntimeError)

    async def test_no_url_sends_usage_message(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=None)

        mock_ctx.send.assert_awaited_once()
        msg = mock_ctx.send.call_args.kwargs["embed"].description
        assert "-remove" in msg

    async def test_no_match_sends_not_found_embed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(removed=[], positions=[])
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=notfound"
        )

        mock_ctx.send.assert_awaited_once()
        embed = mock_ctx.send.call_args[1]["embed"]
        assert "No queued song is that link" in embed.description

    async def test_match_sends_removal_embed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(1)],
                positions=[2],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        calls = mock_ctx.send.await_args_list
        # First call: removal embed
        first_kwargs = calls[0][1]
        assert "embed" in first_kwargs
        removal_embed = first_kwargs["embed"]
        assert "Removed" in removal_embed.title

    async def test_match_sends_updated_queue_embed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        queue_embed = discord.Embed(title="Queue")
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(1)],
                positions=[1],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=queue_embed)
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        calls = mock_ctx.send.await_args_list
        assert len(calls) == 2
        second_kwargs = calls[1][1]
        assert "embed" in second_kwargs
        assert second_kwargs["embed"] is queue_embed

    async def test_match_adds_trash_reaction(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(1)],
                positions=[1],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        mock_ctx.message.add_reaction.assert_awaited_once_with("🗑️")

    async def test_an_origin_match_explains_itself(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """One argument removing eight songs needs a reason on screen, or it reads
        as the bot having removed more than it was asked to."""
        album = "https://open.spotify.com/album/abc123"
        removed: list[QueueObject] = [_removed_song(i, "spotify.com") for i in range(8)]
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=removed,
                positions=list(range(1, 9)),
                mode=RemoveMode.ORIGIN,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=album)

        fields = {
            f.name: f.value for f in mock_ctx.send.await_args_list[0][1]["embed"].fields
        }
        assert fields["Matched"] == f"{album} — the Spotify link you queued them with"

    async def test_a_search_match_is_quoted_not_linked(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Search text is not a URL — angle-bracketing it would render as a broken
        link, and "them" would be wrong for the single song it took."""
        song = _removed_song(1, "search")
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[song], positions=[2], mode=RemoveMode.ORIGIN
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="never gonna give you up"
        )

        fields = {
            f.name: f.value for f in mock_ctx.send.await_args_list[0][1]["embed"].fields
        }
        assert fields["Matched"] == (
            "never gonna give you up — the search you queued it with"
        )

    async def test_removal_embed_names_what_it_matched(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(1)],
                positions=[3],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)
        url = "https://yt.com/watch?v=abc"

        await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=url)

        removal_embed = mock_ctx.send.await_args_list[0][1]["embed"]
        fields = {f.name: f.value for f in removal_embed.fields}
        # Escaped, and deliberately NOT wrapped in a code span: escaping inside
        # one renders the backslashes literally, and a bare URL auto-links —
        # which the angle-bracket form this replaced also did.
        assert fields["Matched"] == f"{url} — that link, wherever it was queued from"

    async def test_removal_embed_shows_positions(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(2)],
                positions=[1, 4],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        removal_embed = mock_ctx.send.await_args_list[0][1]["embed"]
        field_values = [f.value for f in removal_embed.fields]
        assert any("1" in v and "4" in v for v in field_values)

    async def test_removal_embed_color_is_orange(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(i) for i in range(1)],
                positions=[1],
                mode=RemoveMode.ITEM,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://yt.com/watch?v=abc"
        )

        removal_embed = mock_ctx.send.await_args_list[0][1]["embed"]
        assert removal_embed.colour == discord.Color.orange()

    async def test_lazy_playlist_tracks_are_named_not_rendered_as_unknown(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A Spotify playlist enqueues one lazy YTSource per track, and YTSource has
        no `title`, so the Songs field rendered `?` for every track — the case the
        field exists for, since there is no undo."""
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=RemoveMode.ITEM)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[unresolved(f"Track {i} Artist") for i in range(3)],
                positions=[1, 2, 3],
                mode=RemoveMode.ORIGIN,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(
            music_bot, mock_ctx, needle="https://open.spotify.com/playlist/abc"
        )

        songs = next(
            f
            for f in mock_ctx.send.await_args_list[0][1]["embed"].fields
            if f.name == "Songs"
        )
        assert "Track 0 Artist" in (songs.value or "")
        assert "ytsearch:" not in (songs.value or "")
        assert "?" not in (songs.value or "")


_LIST = "PLtest1234567"
_PLAYLIST = f"https://www.youtube.com/playlist?list={_LIST}"


def _asker(mention: str) -> MagicMock:
    """A requester the reply can name."""
    requester = MagicMock()
    requester.mention = mention
    return requester


async def _drive(
    music_bot: MusicBot,
    mock_ctx: MagicMock,
    *,
    needle: str,
    outcome: RemoveOutcome,
    tier: RemoveMode | None = None,
    score: Callable[[RemoveNeedle], RemoveMode | None] | None = None,
) -> MagicMock:
    """Drive -remove over a stubbed score and outcome, and hand back the `mp` the
    command drove so a test can read what it was asked for. `score` stands in for
    the guild's tier per needle, for a reply that scores a second one."""
    mp = MagicMock()
    mp.removal_tier = (
        MagicMock(side_effect=score)
        if score is not None
        else MagicMock(return_value=tier if tier is not None else outcome.mode)
    )
    mp.queue_remove = AsyncMock(return_value=outcome)
    mp.wait_for_restore = AsyncMock(return_value=True)
    mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
    music_bot.get_mp = MagicMock(return_value=mp)
    await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=needle)
    return mp


def _first_embed(mock_ctx: MagicMock) -> discord.Embed:
    return mock_ctx.send.await_args_list[0][1]["embed"]


def _matched(mock_ctx: MagicMock) -> str:
    fields = {f.name: f.value for f in _first_embed(mock_ctx).fields}
    return fields["Matched"] or ""


class TestTheReplyNamesTheTier:
    """One argument can take one track or ninety-six, and there is no undo — so
    the reply says which of those it did, and offers the link for the other."""

    async def test_a_song_from_a_collection_offers_the_collection_link(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The deliberate narrowness is surprising unless the reply says so: the
        link that would take the rest is rebuilt from the id the needle named."""
        await _drive(
            music_bot,
            mock_ctx,
            needle=f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={_LIST}",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)],
                positions=[4],
                mode=RemoveMode.ITEM_IN_COLLECTION,
                collection_left=95,
            ),
            score=lambda n: (
                RemoveMode.COLLECTION
                if n.text == _PLAYLIST
                else RemoveMode.ITEM_IN_COLLECTION
            ),
        )
        description = _first_embed(mock_ctx).description or ""
        assert "95 more from that playlist are still queued" in description
        assert f"-remove {_PLAYLIST}" in description
        assert _matched(mock_ctx).endswith("— that song from the playlist")

    async def test_the_offered_link_takes_every_paste_of_the_collection(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        music_player: MusicPlayer,
    ) -> None:
        """The offer is a promise. When one paste of the playlist was typed as
        the page link, that spelling matches it at ORIGIN and would take that
        paste alone, so the reply offers a spelling nothing was queued by."""

        def walk(pasted: str) -> list[QueueObject]:
            return [
                QueueObject(
                    webpage_url=f"https://www.youtube.com/watch?v={video}",
                    title=f"{video} from {pasted[-20:]}",
                    requester=mock_ctx.author,
                    user_input=pasted,
                    source_id=video,
                    collection_id=_LIST,
                )
                for video in ("AAAAAAAAAAA", "BBBBBBBBBBB")
            ]

        await music_player.queue.put(
            walk(_PLAYLIST)
            + walk(f"https://www.youtube.com/watch?v=BBBBBBBBBBB&list={_LIST}")
        )
        music_bot.get_mp = MagicMock(return_value=music_player)
        remove = command_callback(MusicBot.remove)

        await remove(
            music_bot, mock_ctx, needle=f"https://youtu.be/AAAAAAAAAAA?list={_LIST}"
        )
        offer = _first_embed(mock_ctx).description or ""
        assert "2 more from that playlist are still queued" in offer
        link = offer.split("`-remove ")[1].split("`")[0]
        await remove(music_bot, mock_ctx, needle=link)

        assert music_player.queue.display_items() == []

    async def test_no_link_is_offered_when_every_spelling_was_pasted(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Each spelling the reply could offer reaches ORIGIN somewhere, so none
        of them would take the rest: the count stands alone."""
        await _drive(
            music_bot,
            mock_ctx,
            needle=f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list={_LIST}",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)],
                positions=[4],
                mode=RemoveMode.ITEM_IN_COLLECTION,
                collection_left=95,
            ),
            score=lambda n: (
                RemoveMode.ITEM_IN_COLLECTION if n.source_id else RemoveMode.ORIGIN
            ),
        )
        description = _first_embed(mock_ctx).description or ""
        assert "95 more from that playlist are still queued." in description
        assert "removes them all" not in description

    @pytest.mark.parametrize(
        "host", ["m.youtube.com", "music.youtube.com", "www.youtube-nocookie.com"]
    )
    async def test_a_youtube_subdomain_link_is_called_a_youtube_video(
        self, host: str, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Only `youtube.com` and `youtu.be` are ROUTED as YouTube, so the link a
        phone copies parses as an ordinary one — but the reply names the service
        the person actually pasted rather than calling it "that link"."""
        await _drive(
            music_bot,
            mock_ctx,
            needle=f"https://{host}/watch?v=dQw4w9WgXcQ",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)], positions=[2], mode=RemoveMode.ITEM
            ),
        )
        assert _matched(mock_ctx).endswith(
            "— that YouTube video, wherever it was queued from"
        )

    async def test_a_soundcloud_phone_link_is_called_a_soundcloud_track(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`m.soundcloud.com` is routed as an ordinary link too, and names the same
        track as its `soundcloud.com` link, so the reply names it as one."""
        await _drive(
            music_bot,
            mock_ctx,
            needle="https://m.soundcloud.com/artist/track-name",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)], positions=[2], mode=RemoveMode.ITEM
            ),
        )
        assert _matched(mock_ctx).endswith(
            "— that SoundCloud track, wherever it was queued from"
        )

    async def test_a_collection_link_that_matched_one_item_names_the_collection(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A playlist link naming no song reaches ITEM only through the literal
        leg — an entry whose own listing URL is that playlist link, which is what
        an unstamped or oddly-canonicalised entry looks like. The reply calls it
        the playlist, not "that link"."""
        await _drive(
            music_bot,
            mock_ctx,
            needle=_PLAYLIST,
            outcome=RemoveOutcome(
                removed=[_removed_song(1)], positions=[3], mode=RemoveMode.ITEM
            ),
        )
        assert _matched(mock_ctx).endswith(
            "— that playlist, wherever it was queued from"
        )

    async def test_a_link_to_another_site_is_just_a_link(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The other half of the same branch: a host the bot knows nothing about
        has no service to name."""
        await _drive(
            music_bot,
            mock_ctx,
            needle="https://vimeo.com/123456789",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)], positions=[2], mode=RemoveMode.ITEM
            ),
        )
        assert _matched(mock_ctx).endswith("— that link, wherever it was queued from")

    async def test_a_mix_is_called_a_mix(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """yt-dlp walks a Mix window by window, so calling it a playlist would
        promise a list with a visible end."""
        await _drive(
            music_bot,
            mock_ctx,
            needle="https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDabcdef",
            outcome=RemoveOutcome(
                removed=[_removed_song(1)],
                positions=[2],
                mode=RemoveMode.ITEM_IN_COLLECTION,
                collection_left=3,
            ),
        )
        assert _matched(mock_ctx).endswith("— that song from the Mix")
        assert "from that Mix" in (_first_embed(mock_ctx).description or "")

    async def test_a_collection_removal_names_an_album_as_an_album(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        await _drive(
            music_bot,
            mock_ctx,
            needle="https://open.spotify.com/album/6WgSCcRfaXuBVfM2TpV0Kl?si=q",
            outcome=RemoveOutcome(
                removed=[
                    QueueObject(
                        webpage_url="https://yt.com/v=1",
                        title="A",
                        requester=_asker("@Ann"),
                    ),
                    QueueObject(
                        webpage_url="https://yt.com/v=2",
                        title="B",
                        requester=_asker("@Ann"),
                    ),
                ],
                positions=[1, 2],
                mode=RemoveMode.COLLECTION,
            ),
        )
        assert _matched(mock_ctx).endswith("— that album")

    async def test_a_collection_removal_names_whose_pastes_went(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A collection link crosses pastes, so it can take out songs the caller
        did not queue. Naming them is what makes that legible."""
        mine = QueueObject(
            webpage_url="https://yt.com/v=1", title="A", requester=_asker("@Ann")
        )
        theirs = QueueObject(
            webpage_url="https://yt.com/v=2", title="B", requester=_asker("@Bo")
        )
        await _drive(
            music_bot,
            mock_ctx,
            needle=f"{_PLAYLIST}&si=q",
            outcome=RemoveOutcome(
                removed=[mine, theirs], positions=[1, 2], mode=RemoveMode.COLLECTION
            ),
        )
        assert _matched(mock_ctx).endswith("— that playlist (queued by @Ann and @Bo)")

    async def test_one_requester_is_not_named(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Every ordinary removal is one person's own songs, and naming them back
        to themselves reads as an accusation."""
        asker = _asker("@Ann")
        await _drive(
            music_bot,
            mock_ctx,
            needle=f"{_PLAYLIST}&si=q",
            outcome=RemoveOutcome(
                removed=[
                    QueueObject(
                        webpage_url="https://yt.com/v=1", title="A", requester=asker
                    ),
                    QueueObject(
                        webpage_url="https://yt.com/v=2", title="B", requester=asker
                    ),
                ],
                positions=[1, 2],
                mode=RemoveMode.COLLECTION,
            ),
        )
        assert _matched(mock_ctx).endswith("— that playlist")

    @pytest.mark.parametrize(
        "blocked, said",
        [
            ("playing", "That's playing now; `-skip` stops it."),
            ("claimed", "That song is starting now; `-skip` once it plays."),
        ],
    )
    async def test_what_could_not_be_removed_points_at_skip(
        self, music_bot: MusicBot, mock_ctx: MagicMock, blocked: str, said: str
    ) -> None:
        """The song playing or starting is never taken from under the loop, so a
        needle that named it gets an answer rather than silence."""
        await _drive(
            music_bot,
            mock_ctx,
            needle="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            outcome=RemoveOutcome(
                removed=[],
                positions=[],
                mode=None,
                blocked=cast(Any, blocked),
            ),
            tier=RemoveMode.ITEM,
        )
        assert said in (_first_embed(mock_ctx).description or "")

    @pytest.mark.parametrize(
        "needle, said",
        [
            (
                "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
                "No queued song is that Spotify track",
            ),
            (
                f"{_PLAYLIST}&si=q",
                "Nothing queued came from that playlist",
            ),
            ("never gonna give you up", "No queued song was asked for with"),
        ],
        ids=["item", "collection", "search"],
    )
    async def test_a_no_match_reads_as_what_it_looked_for(
        self, music_bot: MusicBot, mock_ctx: MagicMock, needle: str, said: str
    ) -> None:
        """A collection link did not fail to find a song — it found nothing from
        that collection, which is a different sentence."""
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=None)
        mp.wait_for_restore = AsyncMock(return_value=True)
        music_bot.get_mp = MagicMock(return_value=mp)

        await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=needle)

        assert said in (_first_embed(mock_ctx).description or "")

    async def test_a_quoted_search_reaches_what_play_queued(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """discord.py hands a quoted argument through with its quotes, and -play
        unquotes its own. Without the same unquote here, `-remove "some song"`
        misses the song `-play "some song"` queued."""
        mp = await _drive(
            music_bot,
            mock_ctx,
            needle='"never gonna give you up"',
            outcome=RemoveOutcome(
                removed=[_removed_song(1)], positions=[1], mode=RemoveMode.ORIGIN
            ),
        )
        assert mp.queue_remove.await_args is not None
        assert mp.queue_remove.await_args.args[0].text == "never gonna give you up"
        assert _matched(mock_ctx).startswith("never gonna give you up")

    async def test_the_span_and_the_log_carry_the_removal(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        span: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """What says, after the rollout, whether the pre-identity entries are gone:
        one line per removal, with the tier and the unstamped count on it."""
        stamped = QueueObject(
            webpage_url="https://yt.com/v=1",
            title="A",
            requester=MagicMock(),
            source_id="dQw4w9WgXcQ",
        )
        unstamped = QueueObject(
            webpage_url="https://yt.com/v=2", title="B", requester=MagicMock()
        )
        with caplog.at_level(logging.INFO, logger="src.commands.remove"):
            await _drive(
                music_bot,
                mock_ctx,
                needle="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                outcome=RemoveOutcome(
                    removed=[stamped, unstamped],
                    positions=[1, 2],
                    mode=RemoveMode.ITEM,
                    prefetch_settled=True,
                ),
            )

        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded == {
            "remove.tier": "item",
            "remove.count": 2,
            "remove.needle_kind": "youtube",
            "remove.short_link": "none",
            "remove.unstamped_hits": 1,
            "remove.inflight_dropped": 0,
            "remove.blocked": "none",
            "remove.prefetch_settled": True,
        }
        assert "tier=item, count=2" in caplog.text
        assert "unstamped_hits=1" in caplog.text


class TestAShortLinkNeedle:
    """`-remove <short link>` resolves once, then matches the song its target
    names — while the paste itself still matches at ORIGIN, which is what makes a
    re-paste of the message that queued the song work."""

    _SHORT = "https://spotify.link/AbCdEfGhIjK"
    _TRACK = "4uLU6hMCjMI75M1A2tKUQC"

    @staticmethod
    def _session(status: int = 307, location: str | None = None) -> MagicMock:
        response = MagicMock()
        response.status = status
        response.headers = {} if location is None else {"Location": location}
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        return session

    async def _run(
        self,
        music_bot: MusicBot,
        mock_ctx: MagicMock,
        *,
        session: MagicMock,
        tier: RemoveMode | None,
    ) -> MagicMock:
        mp = MagicMock()
        mp.removal_tier = MagicMock(return_value=tier)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(
                removed=[_removed_song(1)] if tier else [],
                positions=[2] if tier else [],
                mode=tier,
            )
        )
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        music_bot.get_mp = MagicMock(return_value=mp)
        with patch("src.short_links._get_session", return_value=session):
            await command_callback(MusicBot.remove)(
                music_bot, mock_ctx, needle=self._SHORT
            )
        return mp

    async def test_the_needle_carries_the_targets_ids(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The short code names nothing on its own; what the queue can match is
        the track it leads to."""
        target = f"https://open.spotify.com/track/{self._TRACK}"
        mp = await self._run(
            music_bot,
            mock_ctx,
            session=self._session(307, target),
            tier=RemoveMode.ITEM,
        )
        needle = mp.queue_remove.await_args.args[0]
        assert needle.source_id == self._TRACK
        # Still the paste, so ORIGIN matches the message that queued it.
        assert needle.text == self._SHORT

    async def test_a_dead_code_says_the_link_leads_nowhere(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """ORIGIN ran on the typed text and matched nothing, so the reply has to
        explain the half the user cannot see: the link itself led nowhere."""
        await self._run(music_bot, mock_ctx, session=self._session(200), tier=None)
        assert "doesn't lead to a song or playlist" in (
            _first_embed(mock_ctx).description or ""
        )

    async def test_a_failed_request_says_so_instead(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A timeout is not a dead link: the code may be fine, and re-running the
        command is worth suggesting."""
        session = MagicMock()
        session.get.side_effect = TimeoutError()
        await self._run(music_bot, mock_ctx, session=session, tier=None)
        assert "Couldn't open that short link just now" in (
            _first_embed(mock_ctx).description or ""
        )

    async def test_the_span_carries_the_resolve(
        self, music_bot: MusicBot, mock_ctx: MagicMock, span: MagicMock
    ) -> None:
        target = f"https://open.spotify.com/track/{self._TRACK}"
        await self._run(
            music_bot,
            mock_ctx,
            session=self._session(307, target),
            tier=RemoveMode.ITEM,
        )
        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["remove.short_link"] == "resolved"
        assert recorded["remove.needle_kind"] == "spotify"


class TestRemoveByPosition:
    @staticmethod
    def _mp(outcome: RemoveOutcome, *, size: int = 7) -> MagicMock:
        mp = MagicMock()
        mp.queue_remove = AsyncMock()
        mp.queue_remove_positions = AsyncMock(return_value=outcome)
        mp.wait_for_restore = AsyncMock(return_value=True)
        mp.queue_embed = MagicMock(return_value=discord.Embed(title="Queue"))
        mp.queue.display_size = MagicMock(return_value=size)
        return mp

    async def _run(self, music_bot: MusicBot, mock_ctx: MagicMock, needle: str) -> None:
        mock_ctx.message.add_reaction = AsyncMock()
        await command_callback(MusicBot.remove)(music_bot, mock_ctx, needle=needle)

    async def test_positions_copied_from_a_reply_remove_those_songs(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The reply names what stayed as `#1`, and the user pastes that back."""
        mp = self._mp(
            RemoveOutcome(
                removed=[_removed_song(3), _removed_song(5)], positions=[3, 5]
            )
        )
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos #3, #5")

        mp.queue_remove_positions.assert_awaited_once()
        assert mp.queue_remove_positions.await_args.args[0] == (3, 5)

    async def test_a_partly_claimed_removal_names_what_stayed(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`--pos 1 3` while #1 is starting: #3 goes, #1 cannot, and the only place
        that is explained is this field — without it the reply reads as though the
        whole ask succeeded."""
        mp = self._mp(
            RemoveOutcome(removed=[_removed_song(3)], positions=[3], starting=(1,))
        )
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 1 3")

        reply = mock_ctx.send.await_args_list[0].kwargs["embed"]
        fields = {f.name: f.value or "" for f in reply.fields}
        assert "#1 is starting now" in fields["Not removed"]
        assert "#3: Song 3" in fields["Song"]

    async def test_a_positional_removal_waits_for_the_restore(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """A restore re-queues from Redis, so removing a position mid-restore would
        number against a queue that is still filling."""
        mp = self._mp(RemoveOutcome(removed=[], positions=[]))
        mp.wait_for_restore = AsyncMock(return_value=False)
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 3")

        mp.queue_remove_positions.assert_not_awaited()

    async def test_the_positional_path_records_what_it_did(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """The needle half puts eight attributes on the span; this half put none, so
        half of one command was invisible to a trace."""
        mp = self._mp(
            RemoveOutcome(removed=[_removed_song(3)], positions=[3], starting=(1,))
        )
        music_bot.get_mp = MagicMock(return_value=mp)

        with recording_span() as span:
            await self._run(music_bot, mock_ctx, "--pos 1 3")

        recorded = {c.args[0]: c.args[1] for c in span.set_attribute.call_args_list}
        assert recorded["remove.tier"] == "position"
        assert recorded["remove.count"] == 1
        assert recorded["remove.asked"] == 2
        assert recorded["remove.blocked"] == "starting"

    async def test_names_what_went_at_the_position_it_held(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._mp(RemoveOutcome(removed=[_removed_song(3)], positions=[3]))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 3")

        mp.queue_remove_positions.assert_awaited_once_with((3,))
        mp.queue_remove.assert_not_awaited()
        reply, queue = (c.kwargs["embed"] for c in mock_ctx.send.await_args_list)
        assert reply.title == "Removed 1 song from the queue"
        assert reply.fields[0].value == "#3: Song 3"
        assert queue is mp.queue_embed.return_value
        mock_ctx.message.add_reaction.assert_awaited_once_with("🗑️")

    async def test_a_position_deeper_than_the_listing_still_reaches_the_queue(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-queue` renders ten rows, but a queued confirmation names `#12` off the
        real depth — so the listing's window is not how deep a position can be. The
        queue itself answers what is past the end."""
        mp = self._mp(RemoveOutcome(removed=[], positions=[], missing=(11,), size=4))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 3 11")

        mp.queue_remove_positions.assert_awaited_once_with((3, 11))
        described = mock_ctx.send.await_args_list[0].kwargs["embed"].description
        assert "the queue has 4 songs" in described and "#11 is" in described

    @pytest.mark.parametrize("argument", ["--pos 3,5", "--pos 3, 5", "--pos 3 ,5"])
    async def test_commas_separate_positions_as_well_as_spaces(
        self, argument: str, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """Every reply prints them as `#3, #5`, so that is the form a user copies
        back into the command."""
        mp = self._mp(RemoveOutcome(removed=[], positions=[]))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, argument)

        mp.queue_remove_positions.assert_awaited_once_with((3, 5))

    @pytest.mark.parametrize("needle", ["--pos", "--pos 0", "--pos x"])
    async def test_anything_but_positions_gets_the_usage(
        self, needle: str, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._mp(RemoveOutcome(removed=[], positions=[]))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, needle)

        mp.queue_remove_positions.assert_not_awaited()
        assert (
            "--pos <positions>" in mock_ctx.send.await_args.kwargs["embed"].description
        )

    async def test_a_single_dash_gets_the_hint(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._mp(RemoveOutcome(removed=[], positions=[]))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "-pos 3")

        mp.queue_remove_positions.assert_not_awaited()
        mp.queue_remove.assert_not_awaited()
        assert "`--pos`" in mock_ctx.send.await_args.kwargs["embed"].description

    async def test_a_position_past_the_end_says_so_and_shows_the_queue(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._mp(RemoveOutcome(removed=[], positions=[], missing=(9,), size=7))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 9")

        notice, queue = (c.kwargs["embed"] for c in mock_ctx.send.await_args_list)
        assert "the queue has 7 songs, and #9 is past the end" in notice.description
        assert queue is mp.queue_embed.return_value

    async def test_the_starting_song_is_named_with_the_command_that_stops_it(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        mp = self._mp(RemoveOutcome(removed=[], positions=[], starting=(1,)))
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "--pos 1")

        described = mock_ctx.send.await_args.kwargs["embed"].description
        assert "#1 is starting now" in described and "-skip" in described

    async def test_a_bare_number_is_still_a_needle_and_suggests_the_flag(
        self, music_bot: MusicBot, mock_ctx: MagicMock
    ) -> None:
        """`-remove 3` still removes a song queued by searching "3"."""
        mp = self._mp(RemoveOutcome(removed=[], positions=[]))
        # A needle goes through the tier score, unlike a position.
        mp.removal_tier = MagicMock(return_value=RemoveMode.ORIGIN)
        mp.queue_remove = AsyncMock(
            return_value=RemoveOutcome(removed=[], positions=[])
        )
        music_bot.get_mp = MagicMock(return_value=mp)

        await self._run(music_bot, mock_ctx, "3")

        assert mp.queue_remove.await_args.args[0].text == "3"
        mp.queue_remove_positions.assert_not_awaited()
        assert (
            "`-remove --pos 3`" in mock_ctx.send.await_args.kwargs["embed"].description
        )
