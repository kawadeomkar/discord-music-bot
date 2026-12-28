"""`-remove` — drop the queued songs a link or a search names, and say which went."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Optional

import discord
from discord.ext import commands
from opentelemetry import trace

from src.guild_queue import (
    POS_FLAG,
    RemoveMode,
    RemoveNeedle,
    RemoveOutcome,
    as_position,
    best_tier,
    item_label,
    remove_matcher,
    split_remove_args,
)
from src.musicplayer import MusicPlayer
from src.play_placement import PlayRequest, play_key
from src.short_links import Outcome, UnresolvedShortLinkError, resolve_needle
from src.sources import URLSource, unquote_argument, youtube_playlist_url
from src.util import (
    ECHO_ROW_MAX,
    EMBED_FIELD_LIMIT,
    QUEUE_MESSAGE_ROWS_PLUS_ONE,
    get_logger,
    notice_embed,
    pluralize,
    queue_message,
    send_embed,
    truncate,
)
from src.commands._common import await_restore, dropped_request_field, echo

if TYPE_CHECKING:
    # A runtime import would close the cycle (musicbot imports this module); the cog
    # is only named in annotations. Same guard recovery.py and musicplayer.py use.
    from src.musicbot import MusicBot

log = get_logger(__name__)


# The most dropped positions worth spelling out.
_MAX_SHOWN_POSITIONS = 60

# What each kind of link names, for a reply that says what it looked for. A
# search names no item, so it never reaches these.
_WHAT_IT_NAMES = {
    URLSource.YOUTUBE: "that YouTube video",
    URLSource.SPOTIFY: "that Spotify track",
    URLSource.SOUNDCLOUD: "that SoundCloud track",
    URLSource.OTHER: "that link",
}


def _position_hint(text: str) -> str:
    """The `--pos` nudge for a needle that is a bare number, or "".

    A bare number is a search, and a search for "3" matches nothing in almost every
    queue — so the reply that carries this is usually the no-match one, and both
    replies a number can reach offer it."""
    position = as_position(text)
    return (
        ""
        if position is None
        else f"\nTo remove by position: `-remove {POS_FLAG} {position}`."
    )


def _positions_label(positions: tuple[int, ...]) -> str:
    return ", ".join(f"#{p}" for p in positions)


# The service a link belongs to, for the ORIGIN reply that names what was typed.
_SERVICE = {
    URLSource.YOUTUBE: "YouTube ",
    URLSource.SPOTIFY: "Spotify ",
    URLSource.SOUNDCLOUD: "SoundCloud ",
}


def _field(value: str) -> str:
    """An embed field value that cannot 400 the send, which happens AFTER the
    queue has been mutated."""
    return truncate(value, EMBED_FIELD_LIMIT)


def _what_it_names(needle: RemoveNeedle) -> str:
    """The thing the needle points at, in a reply's own words: the collection when
    it names one alone, else the item."""
    if needle.noun and not needle.source_id:
        return f"that {needle.noun}"
    return _WHAT_IT_NAMES.get(needle.kind, "that link")


def _requester_names(outcome: RemoveOutcome) -> str:
    """ " (queued by @A and @B)" when one collection link took out more than one
    person's paste, and "" when they are all one person's — which is every
    ordinary removal."""
    seen: list[str] = []
    for item in outcome.removed:
        mention = item.requester.mention
        if mention not in seen:
            seen.append(mention)
    if len(seen) < 2:
        return ""
    return f" (queued by {', '.join(seen[:-1])} and {seen[-1]})"


def _matched_label(outcome: RemoveOutcome, needle: RemoveNeedle) -> str:
    """How the removal matched, for the reply's "Matched" field: the tier in the
    user's own terms, so a song link that took one track out of a playlist reads
    differently from the playlist link that emptied it."""
    # Not a code span: inside one Discord renders safe_label's backslashes literally.
    shown = echo(needle.text)
    them = "them" if len(outcome.removed) > 1 else "it"
    if outcome.mode is RemoveMode.ORIGIN:
        if needle.kind is URLSource.SEARCH:
            return f"{shown} — the search you queued {them} with"
        service = _SERVICE.get(needle.kind, "")
        return f"{shown} — the {service}link you queued {them} with"
    if outcome.mode is RemoveMode.ITEM_IN_COLLECTION:
        return f"{shown} — that song from the {needle.noun}"
    if outcome.mode is RemoveMode.COLLECTION:
        return f"{shown} — that {needle.noun}{_requester_names(outcome)}"
    return f"{shown} — {_what_it_names(needle)}, wherever it was queued from"


def _still_queued(
    outcome: RemoveOutcome,
    needle: RemoveNeedle,
    tier_in_guild: Callable[[RemoveNeedle], Optional[RemoveMode]],
) -> str:
    """The line under an ITEM_IN_COLLECTION removal that offers the whole
    collection, since a song's link deliberately took only the song. The link
    offered is one the guild scores at COLLECTION: a spelling a paste was typed
    as matches that paste at ORIGIN and would take it alone."""
    left = outcome.collection_left
    if not left or outcome.mode is not RemoveMode.ITEM_IN_COLLECTION:
        return ""
    still = (
        f"\n\n{left} more from that {needle.noun} {pluralize(left, 'is', 'are')} "
        "still queued"
    )
    for link in (
        youtube_playlist_url(needle.collection_id),
        f"https://youtube.com/playlist?list={needle.collection_id}",
    ):
        if tier_in_guild(remove_matcher(link)) is RemoveMode.COLLECTION:
            return f"{still} — `-remove {link}` removes them all."
    return f"{still}."


def _blocked_line(outcome: RemoveOutcome) -> str:
    """What matched but could not be removed. A claimed song is the one Redis
    LPOPs next, so neither it nor the playing song is ever taken out from under
    the loop."""
    if outcome.blocked == "playing":
        return "\n\nThat's playing now; `-skip` stops it."
    if outcome.blocked == "claimed":
        return "\n\nThat song is starting now; `-skip` once it plays."
    return ""


def _no_match_line(needle: RemoveNeedle, short: Optional[Outcome] = None) -> str:
    """Why nothing went, in terms of what was looked for: a link says what it
    named, and a search says it matched no ask."""
    if short is not None and short is not Outcome.RESOLVED:
        # A short link that led nowhere names nothing to match by id; only a
        # re-paste of it could have matched, and it did not.
        return UnresolvedShortLinkError(short).user_message
    if needle.kind is URLSource.SEARCH:
        return f"No queued song was asked for with: {echo(needle.text)}"
    if needle.noun and not needle.source_id:
        return f"Nothing queued came from that {needle.noun}: {echo(needle.text)}"
    return f"No queued song is {_what_it_names(needle)}: {echo(needle.text)}"


def _record(
    needle: RemoveNeedle,
    tier: Optional[RemoveMode],
    outcome: Optional[RemoveOutcome],
    dropped: list[PlayRequest],
    short: Optional[Outcome] = None,
) -> None:
    """One span and one log line per removal. `unstamped` is what says when the
    entries queued before the identity fields existed are finally gone."""
    removed = outcome.removed if outcome is not None else []
    unstamped = sum(1 for i in removed if not i.source_id and not i.collection_id)
    attributes = {
        "remove.tier": tier.value if tier is not None else "none",
        "remove.count": len(removed),
        "remove.needle_kind": needle.kind.value,
        "remove.short_link": short.value if short is not None else "none",
        "remove.unstamped_hits": unstamped,
        "remove.inflight_dropped": len(dropped),
        "remove.blocked": (
            outcome.blocked if outcome is not None and outcome.blocked else "none"
        ),
        "remove.prefetch_settled": (
            outcome.prefetch_settled if outcome is not None else False
        ),
    }
    span = trace.get_current_span()
    for key, value in attributes.items():
        span.set_attribute(key, value)
    log.info(
        "-remove: " + ", ".join(f"{k.split('.')[1]}={v}" for k, v in attributes.items())
    )


def _record_positions(asked: tuple[int, ...], outcome: RemoveOutcome) -> None:
    """The positional half's span and log line. The needle half records eight
    attributes and this recorded none, so one command was observable two ways."""
    attributes: dict[str, object] = {
        "remove.tier": "position",
        "remove.count": len(outcome.removed),
        "remove.asked": len(asked),
        "remove.missing": len(outcome.missing),
        "remove.blocked": "starting" if outcome.starting else "none",
        "remove.prefetch_settled": outcome.prefetch_settled,
    }
    span = trace.get_current_span()
    for key, value in attributes.items():
        span.set_attribute(key, value)  # pyright: ignore[reportArgumentType]
    log.info(
        "-remove: " + ", ".join(f"{k.split('.')[1]}={v}" for k, v in attributes.items())
    )


async def run(
    ctx: commands.Context, needle: Optional[str], *, mp: MusicPlayer, cog: MusicBot
) -> None:
    """`-remove` — drop every queued song the argument names, at the one tier it
    names them: the exact ask, one song of a collection, a whole collection, or a
    song wherever it was queued. Then report the positions that went and the queue
    that is left."""
    if needle is None:
        await ctx.send(
            embed=notice_embed(
                "`-remove <link or search text>` — removes every queued "
                "song that matches. Give it the link from the **Now Playing** "
                "card or `-queue`, the text or link you queued with, or a "
                "collection link to remove every track it added."
                "\n\n"
                f"`-remove {POS_FLAG} <positions>` — removes the songs at those "
                "positions in `-queue`, as the queue stands when you send it.",
                discord.Color.blue(),
            )
        )
        return
    args = split_remove_args(needle)
    if args.dash_typo is not None:
        await ctx.send(
            embed=notice_embed(
                f"Did you mean `{args.dash_typo}`? Options take two dashes.",
                discord.Color.orange(),
            )
        )
        return
    if args.positions is not None:
        await _run_positions(ctx, args.positions, mp=mp)
        return
    if not await await_restore(ctx, mp):
        return
    # Unquoted like -play's own argument: discord.py hands a quoted search through
    # with its quotes, and `-remove "some song"` has to reach what -play queued.
    text = unquote_argument(needle)
    # The last await before the score: a short link is resolved once, and its ids
    # are what the needle names. ORIGIN still compares the text as typed.
    target, short = await resolve_needle(text, redis=cog.redis)
    parsed = remove_matcher(text, target=target)
    key = play_key(ctx)

    def ask_tier(request: PlayRequest) -> Optional[RemoveMode]:
        return parsed.tier_of_ask(request.query, request.source)

    def tier_in_guild(other: RemoveNeedle) -> Optional[RemoveMode]:
        asks = (other.tier_of_ask(r.query, r.source) for r in cog._plays.scan(key))
        return best_tier([*asks, mp.removal_tier(other)])

    # Scored between puts with no await in between, so the tier is one state of
    # the world: the requests still resolving, then the queue, the playing song
    # and the prefetch. A request that placed has its songs in the queue.
    async with cog._plays.between_puts(key):
        tier = tier_in_guild(parsed)
        # Only the requests that reach the removal's own tier: a song's link never
        # cancels a collection that is still loading.
        dropped = (
            cog._plays.inflight(key, "remove", lambda r: ask_tier(r) is tier)
            if tier is not None
            else []
        )

    if tier is None:
        _record(parsed, None, None, [], short)
        await send_embed(
            ctx,
            "",
            _no_match_line(parsed, short) + _position_hint(parsed.text),
            discord.Color.red(),
        )
        return
    outcome = await mp.queue_remove(parsed, tier)
    _record(parsed, tier, outcome, dropped, short)
    positions = outcome.positions
    if not positions:
        stopped = (
            f"Stopped {len(dropped)} {pluralize(len(dropped), 'request')} that "
            f"{pluralize(len(dropped), 'was', 'were')} still loading."
            if dropped
            else _no_match_line(parsed, short)
        )
        stopped += _position_hint(parsed.text)
        await send_embed(
            ctx,
            "",
            stopped + _blocked_line(outcome),
            discord.Color.orange()
            if dropped or outcome.blocked
            else discord.Color.red(),
            fields=dropped_request_field(dropped),
        )
        return
    count = len(positions)
    noun = pluralize(count, "song")
    pos_label = pluralize(count, "Position")
    # A collection link drops as many positions as it had; a raw join passes
    # the field limit at 227 of them.
    shown = positions[:_MAX_SHOWN_POSITIONS]
    pos_str = ", ".join(str(p) for p in shown)
    if len(positions) > len(shown):
        pos_str += f", …and {len(positions) - len(shown)} more"
    await send_embed(
        ctx,
        f"Removed {count} {noun} from the queue",
        _still_queued(outcome, parsed, tier_in_guild) + _blocked_line(outcome),
        discord.Color.orange(),
        fields=[
            ("Matched", _field(_matched_label(outcome, parsed)), False),
            (f"{pos_label} removed", _field(pos_str), False),
            # Titles, like -clear: there is no undo, so a bare count cannot
            # tell whether it took what the user meant.
            (
                "Songs",
                _field(
                    queue_message(
                        [
                            echo(item_label(i), ECHO_ROW_MAX)
                            # Sliced before the echo; see the constant.
                            for i in outcome.removed[:QUEUE_MESSAGE_ROWS_PLUS_ONE]
                        ]
                    )
                ),
                False,
            ),
            *(dropped_request_field(dropped) or []),
        ],
    )
    await ctx.send(embed=mp.queue_embed())
    await ctx.message.add_reaction("🗑️")


async def _run_positions(
    ctx: commands.Context, positions: tuple[int, ...], *, mp: MusicPlayer
) -> None:
    """`-remove --pos`: remove whatever sits at those positions now, and show the
    queue as it stands after, so the reply says what went and where things moved."""
    if not positions:
        await ctx.send(
            embed=notice_embed(
                f"`-remove {POS_FLAG} <positions>` takes the numbers `-queue` "
                f"shows, separated by spaces or commas — e.g. "
                f"`-remove {POS_FLAG} 3` or `-remove {POS_FLAG} 3, 5`.",
                discord.Color.red(),
            )
        )
        return
    if not await await_restore(ctx, mp):
        return
    outcome = await mp.queue_remove_positions(positions)
    _record_positions(positions, outcome)
    starting = (
        f"{_positions_label(outcome.starting)} "
        f"{pluralize(len(outcome.starting), 'is', 'are')} starting "
        "now; `-skip` once it plays."
        if outcome.starting
        else ""
    )
    if outcome.missing:
        size = outcome.size
        await ctx.send(
            embed=notice_embed(
                f"Nothing removed: the queue has {size} {pluralize(size, 'song')}, "
                f"and {_positions_label(outcome.missing)} "
                f"{pluralize(len(outcome.missing), 'is', 'are')} "
                "past the end.",
                discord.Color.red(),
            )
        )
        await ctx.send(embed=mp.queue_embed())
        return
    if not outcome.removed:
        await ctx.send(embed=notice_embed(starting, discord.Color.orange()))
        return
    count = len(outcome.removed)
    fields: list[tuple[str, str, bool]] = [
        (
            pluralize(count, "Song"),
            _field(
                "\n".join(
                    f"#{pos}: {echo(item_label(item), ECHO_ROW_MAX)}"
                    for pos, item in zip(outcome.positions, outcome.removed)
                )
            ),
            False,
        )
    ]
    if starting:
        fields.append(("Not removed", _field(starting), False))
    await send_embed(
        ctx,
        f"Removed {count} {pluralize(count, 'song')} from the queue",
        "Positions are the queue's numbers when the command ran.",
        discord.Color.orange(),
        fields=fields,
    )
    await ctx.send(embed=mp.queue_embed())
    await ctx.message.add_reaction("🗑️")
