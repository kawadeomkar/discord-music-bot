"""`-jump` — drop the queued songs before a position and skip to that one."""

from typing import Optional

import discord
from discord.ext import commands
from opentelemetry import trace

from src.commands._common import await_restore, echo
from src.guild_queue import RemoveOutcome, as_position, item_label
from src.musicplayer import MusicPlayer
from src.util import (
    ECHO_ROW_MAX,
    EMBED_FIELD_LIMIT,
    get_logger,
    notice_embed,
    pluralize,
    send_embed,
    truncate,
)

log = get_logger(__name__)

_USAGE = (
    "`-jump <position>` takes a number `-queue` shows — e.g. `-jump 3` skips the "
    "song playing and the two queued before #3, so #3 plays now."
)


def _record(position: int, outcome: RemoveOutcome) -> None:
    """One span and one log line per jump."""
    attributes: dict[str, object] = {
        "jump.position": position,
        "jump.removed": len(outcome.removed),
        "jump.missing": bool(outcome.missing),
        "jump.starting": bool(outcome.starting),
        "jump.prefetch_settled": outcome.prefetch_settled,
    }
    span = trace.get_current_span()
    for key, value in attributes.items():
        span.set_attribute(key, value)  # pyright: ignore[reportArgumentType]
    log.info(
        "-jump: " + ", ".join(f"{k.split('.')[1]}={v}" for k, v in attributes.items())
    )


def _past_the_end(size: int, target: int) -> discord.Embed:
    return notice_embed(
        f"Nothing skipped: the queue has {size} {pluralize(size, 'song')}, and "
        f"#{target} is past the end.",
        discord.Color.red(),
    )


def _removed_field(outcome: RemoveOutcome) -> list[tuple[str, str, bool]]:
    """The dropped songs by the positions they held: there is no undo."""
    if not outcome.removed:
        return []
    rows = "\n".join(
        f"#{pos}: {echo(item_label(item), ECHO_ROW_MAX)}"
        for pos, item in zip(outcome.positions, outcome.removed)
    )
    return [("Removed from the queue", truncate(rows, EMBED_FIELD_LIMIT), False)]


async def run(
    ctx: commands.Context, position: Optional[str], *, mp: Optional[MusicPlayer]
) -> None:
    """`-jump N` — remove queue positions 1..N-1 and stop the song playing, so the
    song at N plays now. `mp` is whatever the guild ALREADY has, as for -skip:
    with no player nothing is playing, and this command must not build one."""
    target = as_position(position.strip()) if position else None
    if target is None:
        await ctx.send(embed=notice_embed(_USAGE, discord.Color.red()))
        return
    vc = ctx.voice_client
    current = mp.current_song if mp is not None else None
    # is_playing() is False while paused, and a paused song is skipped like -skip's.
    if (
        mp is None
        or current is None
        or not isinstance(vc, discord.VoiceClient)
        or not (vc.is_playing() or vc.is_paused())
    ):
        await ctx.send(
            embed=notice_embed(
                "Nothing is playing to jump from. `-remove --pos` drops queued "
                "songs without skipping one.",
                discord.Color.red(),
            )
        )
        return
    if not await await_restore(ctx, mp):
        return
    # Refused here too so the positions handed on are bounded by the queue, not by
    # what was typed; the removal judges `through` again under its mutex.
    if target > (size := mp.queue.display_size()):
        await ctx.send(embed=_past_the_end(size, target))
        return
    outcome = await mp.queue_remove_positions(range(1, target), through=target)
    _record(target, outcome)
    if outcome.missing:
        await ctx.send(embed=_past_the_end(outcome.size, target))
        return
    removed = len(outcome.removed)
    dropped = f"{removed} queued {pluralize(removed, 'song')}"
    if outcome.starting:
        # The loop holds #1 between songs: it plays first, and the target after it.
        await send_embed(
            ctx,
            "",
            f"Skipped {dropped}, but #1 is starting now; `-skip` once it plays.",
            discord.Color.orange(),
            fields=_removed_field(outcome),
        )
        return
    landed = f"**{echo(item_label(outcome.target))}**" if outcome.target else "it"
    # Only the song playing before the removal: one that ended during it already
    # let the next start, and stopping that would skip the target.
    if await mp.stop_live(current, vc):
        skipped = f"**{echo(current.title or '?')}**"
        skipped += f" and {dropped}" if removed else ""
        summary = f"⏭ Skipped {skipped} — {landed} plays now."
    else:
        summary = f"Skipped {dropped} — {landed} plays next."
    await send_embed(
        ctx, "", summary, discord.Color.blue(), fields=_removed_field(outcome)
    )
