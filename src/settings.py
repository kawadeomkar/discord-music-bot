"""The -settings machinery: the registry of every setting chat may show or change,
the grammar that reads one line of chat into a request against it, and the objects
that hold what is stored.

config.py reads the environment and holds each tunable's parsed value; this module
decides what chat may set, in what shape and within what range. The registry and
the grammar do no IO, and every refusal carries the text a reply shows, none of it
quoting the input. BotSettings applies the operator's stored overrides to config's
accessors; GuildSettings caches every server's guild:{id}:config and is its only
writer.
"""

import asyncio
import difflib
import math
import os
import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Optional, Protocol, cast
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis
from discord.ext import commands

from src import config, guild_state
from src.guild_state import (
    ALL_CONFIG_FIELDS,
    CONFIG_DOMAIN,
    DEFAULT_ALONE_TIMEOUT_SECS,
    DEFAULT_IDLE_TIMEOUT_SECS,
    DEFAULT_TIMEZONE,
    DEFAULT_VOLUME,
    OFF_SECS,
    ConfigField,
    ConfigFieldName,
    GuildConfig,
    LoudnessMode,
    is_config_field,
    valid_timezone,
)
from src.queue_progress import card_ceiling
from src.redis_client import (
    BOT_CONFIG_KEY,
    BotConfigStore,
    GuildRedisStore,
    iter_guild_configs,
    read_config_writers,
    scan_guild_config_ids,
)
from src.util import DASHES, fmt_duration, fmt_seconds, get_logger, pluralize

if TYPE_CHECKING:
    # For annotations only: nothing here needs -debug's module at run time.
    from src.debug import DebugSettings

log = get_logger(__name__)


class SettingScope(Enum):
    SERVER = "server"
    BOT = "bot"


class SettingKind(Enum):
    DURATION = "duration"  # whole seconds; renders fmt_duration: 0:10, 5:00, 30:00
    SECONDS = "seconds"  # <= 2 decimal places; renders fmt_seconds: 3s, 0.5s, 120s
    SECONDS_OR_OFF = "seconds_or_off"  # SECONDS, or the word off, stored as OFF_SECS
    PERCENT = "percent"  # integer 0-100, "%" optional; renders 80%
    SWITCH = "switch"  # on/off/true/false/enable/disable/yes/no; renders on/off
    TIMEZONE = "timezone"  # canonical IANA name; renders as stored
    COUNT = "count"  # integer; renders 16
    CHOICE = "choice"  # one of the spec's `choices`; renders as stored


class SettingGroup(Enum):
    """Card sections, rendered in this order."""

    PLAYBACK = "Playback"
    LEAVING_VOICE = "Leaving voice"
    MESSAGES = "Messages"
    LIMITS = "Limits"
    DIAGNOSTICS = "Diagnostics"


# Checked on write and on every read. A callable reads process constants only, never
# another setting's value. A server spec's static bounds are CONFIG_DOMAIN's.
type Bound = float | Callable[[], float]

# A value in its spec's unit: seconds, a whole percent, a count, a switch or a zone.
type SettingValue = bool | int | float | str


@dataclass(frozen=True, slots=True, kw_only=True)
class SettingSpec:
    key: str
    aliases: tuple[str, ...]
    scope: SettingScope
    kind: SettingKind
    group: SettingGroup
    # Read off the card; with spaces as "-" it is the key or one of the aliases.
    label: str
    # One clause: the cards print it on every row.
    summary: str
    # A caveat the summary has no room for; only the one-setting view shows it.
    more: str | None = None
    # Completes "It applies ...".
    applies: str
    # Server scope: the guild:{id}:config field.
    field: ConfigFieldName | None = None
    # CHOICE only: every value it accepts, in the order the cards list them. The
    # first is not the default — `default` is, and it has to be one of these.
    choices: tuple[str, ...] = ()
    minimum: Bound | None
    maximum: Bound | None
    # Another setting's current value: checked when a value is written, never on read.
    write_minimum: Callable[[], float] | None = None
    write_maximum: Callable[[], float] | None = None
    # One sentence each; an out-of-range refusal appends the side the value missed.
    why_minimum: str | None = None
    why_maximum: str | None = None
    # Complete "has to be between A and B here: ..." when a write-only bound refuses;
    # {bound} is that bound, rendered.
    why_write_minimum: str | None = None
    why_write_maximum: str | None = None
    # Server scope's code default; None where the value follows a bot setting or
    # DEBUG_MODE, and for every bot spec, whose default is its env baseline.
    default: float | str | None = None
    # Bot scope: the knob it overrides. None only for debug-default, which is
    # never stored.
    knob: config.AnyKnob | None = None
    # The variable a bot setting shadows. Taken from the knob where there is one.
    env: str | None = None

    def __post_init__(self) -> None:
        if (self.kind is SettingKind.CHOICE) != bool(self.choices):
            # A CHOICE with no choices accepts nothing, and choices on any other
            # kind are never read — both are typos with no runtime symptom.
            raise ValueError(f"{self.key}: choices belong to CHOICE, and only to it")
        if self.choices and self.default not in self.choices:
            raise ValueError(f"{self.key}: default {self.default!r} is not a choice")
        if self.knob is None:
            return
        if self.env is not None:
            raise ValueError(f"{self.key} names both a knob and a variable")
        object.__setattr__(self, "env", self.knob.env)


_NUMERIC_KINDS: Final = frozenset(
    {
        SettingKind.DURATION,
        SettingKind.SECONDS,
        SettingKind.SECONDS_OR_OFF,
        SettingKind.PERCENT,
        SettingKind.COUNT,
    }
)


def _play_resolve_concurrency_max() -> float:
    # One worker stays out of any one server's reach.
    return max(1, config.YTDLP_POOL_WORKERS - 1)


def _longest_card_delay() -> float:
    """The longest delay a playlist card can run with: the most any
    queue-progress-delay setting accepts, or the environment's value if longer."""
    maxima = [
        bound(spec.maximum) or 0.0
        for spec in SETTINGS
        if spec.key == "queue-progress-delay"
    ]
    return max([config.queue_progress_delay_secs.baseline, *maxima])


def _queue_progress_max_floor() -> float:
    return card_ceiling(
        _longest_card_delay(),
        config.queue_progress_tick_secs(),
        config.queue_progress_max_secs.floor,
    )


def _queue_progress_tick_ceiling() -> float:
    return max(0.0, (config.queue_progress_max_secs() - _longest_card_delay()) / 2)


SETTINGS: Final[tuple[SettingSpec, ...]] = (
    SettingSpec(
        key="volume",
        aliases=("vol",),
        scope=SettingScope.SERVER,
        kind=SettingKind.PERCENT,
        group=SettingGroup.PLAYBACK,
        label="Volume",
        summary="Playback level.",
        applies="two songs from now, since the next one is already built",
        field=ConfigField.VOLUME,
        minimum=CONFIG_DOMAIN[ConfigField.VOLUME].lo * 100,
        maximum=CONFIG_DOMAIN[ConfigField.VOLUME].hi * 100,
        default=DEFAULT_VOLUME * 100,
    ),
    SettingSpec(
        key="loudness",
        aliases=("ln", "normalize"),
        scope=SettingScope.SERVER,
        kind=SettingKind.CHOICE,
        group=SettingGroup.PLAYBACK,
        label="Loudness",
        summary="How much the levels between songs are evened out.",
        more=(
            "`peak` caps the loudest peaks and leaves everything below them alone; "
            "`normalize` brings every song to one loudness, measuring each once. "
            "Either one re-encodes rather than copying the audio."
        ),
        applies="from the next song the player builds",
        field=ConfigField.LOUDNESS,
        choices=tuple(mode.value for mode in LoudnessMode),
        minimum=None,
        maximum=None,
        default=LoudnessMode.OFF.value,
    ),
    SettingSpec(
        key="timezone",
        aliases=("tz",),
        scope=SettingScope.SERVER,
        kind=SettingKind.TIMEZONE,
        group=SettingGroup.PLAYBACK,
        label="Timezone",
        summary="Time zone for estimated play times.",
        applies="from the next time a card is drawn",
        field=ConfigField.TIMEZONE,
        minimum=None,
        maximum=None,
        default=DEFAULT_TIMEZONE,
    ),
    SettingSpec(
        key="idle-timeout",
        aliases=("idle", "leave-when-idle"),
        scope=SettingScope.SERVER,
        kind=SettingKind.DURATION,
        group=SettingGroup.LEAVING_VOICE,
        label="Leave when idle",
        summary="How long to stay in voice with nothing queued.",
        applies="the next time the queue runs empty",
        field=ConfigField.IDLE_TIMEOUT,
        minimum=CONFIG_DOMAIN[ConfigField.IDLE_TIMEOUT].lo,
        maximum=CONFIG_DOMAIN[ConfigField.IDLE_TIMEOUT].hi,
        why_minimum=(
            "A shorter wait can end the session while a song is still being looked "
            "up. `-stop` in the bot's voice channel makes it leave right away."
        ),
        why_maximum=(
            "While the bot waits it stays in its channel, and a `-play` from another "
            "channel plays there."
        ),
        default=DEFAULT_IDLE_TIMEOUT_SECS,
    ),
    SettingSpec(
        key="alone-timeout",
        aliases=("alone", "leave-when-alone"),
        scope=SettingScope.SERVER,
        kind=SettingKind.DURATION,
        group=SettingGroup.LEAVING_VOICE,
        label="Leave when alone",
        summary="How long to stay in voice once everyone leaves.",
        more="Music keeps playing while it waits, and those songs count toward history.",
        applies="the next time the channel empties",
        field=ConfigField.ALONE_TIMEOUT,
        minimum=CONFIG_DOMAIN[ConfigField.ALONE_TIMEOUT].lo,
        maximum=CONFIG_DOMAIN[ConfigField.ALONE_TIMEOUT].hi,
        why_maximum=(
            "Music keeps playing while the bot waits alone, and every song counts "
            "toward history."
        ),
        default=DEFAULT_ALONE_TIMEOUT_SECS,
    ),
    SettingSpec(
        key="np-refresh",
        aliases=("progress-bar", "progress-bar-refresh"),
        scope=SettingScope.SERVER,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Progress bar refresh",
        summary="How often the Now Playing bar moves.",
        applies="from the next tick",
        field=ConfigField.NP_REFRESH,
        minimum=CONFIG_DOMAIN[ConfigField.NP_REFRESH].lo,
        maximum=CONFIG_DOMAIN[ConfigField.NP_REFRESH].hi,
        # Never faster than the bot: its value is the channel's edit budget.
        write_minimum=config.now_playing_update_interval_secs,
        why_write_minimum="the bot refreshes no faster than {bound}",
    ),
    SettingSpec(
        key="slow-notice",
        aliases=("lookup-notice",),
        scope=SettingScope.SERVER,
        kind=SettingKind.SECONDS_OR_OFF,
        group=SettingGroup.MESSAGES,
        label="Lookup notice",
        summary="Wait before a slow song lookup posts a notice.",
        applies="from the next -play",
        field=ConfigField.SLOW_NOTICE,
        minimum=CONFIG_DOMAIN[ConfigField.SLOW_NOTICE].lo,
        maximum=CONFIG_DOMAIN[ConfigField.SLOW_NOTICE].hi,
        why_minimum=(
            "Most lookups finish within 4s, so a shorter delay would post the notice "
            "for ordinary ones."
        ),
    ),
    SettingSpec(
        key="queue-progress-delay",
        aliases=("playlist-card",),
        scope=SettingScope.SERVER,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Playlist card",
        summary="Wait before a slow playlist shows a progress card.",
        applies="from the next -play",
        field=ConfigField.QUEUE_PROGRESS_DELAY,
        minimum=CONFIG_DOMAIN[ConfigField.QUEUE_PROGRESS_DELAY].lo,
        maximum=CONFIG_DOMAIN[ConfigField.QUEUE_PROGRESS_DELAY].hi,
        why_minimum=(
            "A ten-track playlist queues in about 2s, so a shorter delay would put "
            "the card up for ordinary ones."
        ),
    ),
    SettingSpec(
        key="debug",
        aliases=("debug-footer",),
        scope=SettingScope.SERVER,
        kind=SettingKind.SWITCH,
        group=SettingGroup.DIAGNOSTICS,
        label="Debug footer",
        summary="Adds trace and bot-load details to every embed here.",
        more="Anyone who can read the channel sees it.",
        applies="immediately",
        field=ConfigField.DEBUG_MODE,
        minimum=None,
        maximum=None,
    ),
    SettingSpec(
        key="np-refresh",
        aliases=("progress-bar", "progress-bar-refresh"),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Progress bar refresh",
        summary="How often the Now Playing bar moves.",
        applies="from the next tick",
        knob=config.now_playing_update_interval_secs,
        minimum=3.0,
        maximum=30.0,
        why_minimum=(
            "Every tick edits the card against the channel's rate limit, which the "
            "bot's other messages there share."
        ),
    ),
    SettingSpec(
        key="heartbeat",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.PLAYBACK,
        label="Heartbeat",
        summary="How often a playing server saves its position.",
        applies="from the next tick",
        knob=config.heartbeat_interval_secs,
        minimum=2.0,
        maximum=30.0,
        why_minimum="Each beat is a Redis write for every server that is playing.",
    ),
    SettingSpec(
        key="slow-notice",
        aliases=("lookup-notice",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Lookup notice",
        summary="Wait before a slow song lookup posts a notice.",
        applies="from the next -play",
        knob=config.play_slow_notice_secs,
        minimum=4.0,
        maximum=60.0,
        why_minimum=(
            "Most lookups finish within 4s, so a shorter delay would post the notice "
            "for ordinary ones."
        ),
    ),
    SettingSpec(
        key="queue-progress-delay",
        aliases=("playlist-card",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Playlist card",
        summary="Wait before a slow playlist shows a progress card.",
        applies="from the next -play",
        knob=config.queue_progress_delay_secs,
        minimum=2.0,
        maximum=60.0,
        why_minimum=(
            "A ten-track playlist queues in about 2s, so a shorter delay would put "
            "the card up for ordinary ones."
        ),
    ),
    SettingSpec(
        key="queue-progress-tick",
        aliases=("playlist-card-tick",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Playlist card tick",
        summary="Shortest gap between the playlist card's edits.",
        applies="from the next card",
        knob=config.queue_progress_tick_secs,
        minimum=3.0,
        maximum=30.0,
        write_maximum=_queue_progress_tick_ceiling,
        why_minimum=(
            "The card shares the channel's rate limit with the Now Playing bar's edits."
        ),
        why_write_maximum=(
            "the card needs two ticks between its longest delay and queue-progress-max, "
            "so a tick of at most {bound}"
        ),
    ),
    SettingSpec(
        key="queue-progress-max",
        aliases=("playlist-card-max",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.MESSAGES,
        label="Playlist card max",
        summary="How long the playlist card updates before it stops.",
        more='Past it the card says "still working" and stops editing.',
        applies="from the next card",
        knob=config.queue_progress_max_secs,
        minimum=120.0,
        maximum=900.0,
        write_minimum=_queue_progress_max_floor,
        why_minimum=(
            "A 5,000-track playlist takes about 100s to look up, so a shorter limit "
            "would stall the card on a lookup that is still working."
        ),
        why_write_minimum=(
            "a card waits up to its longest delay and then needs two ticks, "
            "{bound}, before it can stop"
        ),
    ),
    SettingSpec(
        key="play-inflight-max",
        aliases=("inflight-max",),
        scope=SettingScope.BOT,
        kind=SettingKind.COUNT,
        group=SettingGroup.LIMITS,
        label="Inflight max",
        summary="How many -play requests a server can run at once.",
        applies="from the next -play",
        knob=config.play_inflight_max,
        minimum=1,
        maximum=32,
    ),
    SettingSpec(
        key="play-resolve-concurrency",
        aliases=("resolve-concurrency",),
        scope=SettingScope.BOT,
        kind=SettingKind.COUNT,
        group=SettingGroup.LIMITS,
        label="Resolve concurrency",
        summary="Lookup workers one server can use at once.",
        applies="once a server's lookups in progress have all finished",
        knob=config.play_resolve_concurrency,
        minimum=1,
        maximum=_play_resolve_concurrency_max,
        why_maximum=(
            "One worker stays free, so no one server's lookups can hold the whole pool."
        ),
    ),
    SettingSpec(
        key="play-resolve-wait",
        aliases=("resolve-wait",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.LIMITS,
        label="Resolve wait",
        summary="How long a -play waits for a lookup worker.",
        applies="from the next wait",
        knob=config.play_resolve_wait_secs,
        minimum=30.0,
        maximum=300.0,
        why_minimum=(
            "A pasted burst of links can queue its last request for about half a "
            "minute on a healthy bot."
        ),
    ),
    SettingSpec(
        key="stream-probe-timeout",
        aliases=("probe-timeout",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.PLAYBACK,
        label="Probe timeout",
        summary="Time limit for checking a song's stream.",
        applies="from the next check",
        knob=config.stream_probe_timeout_secs,
        minimum=0.5,
        maximum=config.STREAM_PROBE_TIMEOUT_MAX_SECS,
        why_maximum="A song can wait for the check twice before it starts.",
    ),
    SettingSpec(
        key="loudness-scan-timeout",
        aliases=("scan-timeout",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.PLAYBACK,
        label="Loudness scan timeout",
        summary="How long a song waits to be measured before it plays.",
        more=(
            "Only `loudness normalize` waits, for a song not yet measured; a "
            "queued song is measured before its turn. Past it the song plays at "
            "its own level, measured for next time."
        ),
        applies="from the next song that waits",
        knob=config.loudness_scan_timeout_secs,
        minimum=2.0,
        maximum=config.LOUDNESS_SCAN_TIMEOUT_MAX_SECS,
        why_minimum=(
            "The scan reads up to twenty minutes of the song from the CDN, which "
            "takes a second or two on a healthy connection."
        ),
        why_maximum="Every second of it is silence before the song starts.",
    ),
    SettingSpec(
        key="short-link-timeout",
        aliases=("shortlink-timeout",),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.PLAYBACK,
        label="Short-link timeout",
        summary="Time limit for opening a Spotify or SoundCloud short link.",
        applies="from the next short link",
        knob=config.short_link_timeout_secs,
        minimum=1.0,
        maximum=10.0,
        why_maximum="A -play waits for it with nothing on screen but typing.",
    ),
    SettingSpec(
        key="short-link-concurrency",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.COUNT,
        group=SettingGroup.LIMITS,
        label="Short-link concurrency",
        summary="How many short links the bot opens at the same time.",
        applies="after a restart",
        knob=config.short_link_concurrency,
        minimum=1,
        maximum=16,
        why_maximum="One shortener answers all of them; a burst is still one host.",
    ),
    SettingSpec(
        key="ping-tick",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.DIAGNOSTICS,
        label="Ping tick",
        summary="Shortest gap between -ping's edits.",
        applies="from the next -ping",
        knob=config.ping_tick_secs,
        minimum=1.0,
        maximum=5.0,
    ),
    SettingSpec(
        key="ping-deadline",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.DIAGNOSTICS,
        label="Ping deadline",
        summary="How long -ping waits before marking a check failed.",
        applies="from the next -ping",
        knob=config.ping_deadline_secs,
        minimum=1.0,
        maximum=30.0,
    ),
    SettingSpec(
        key="debug-tick",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.DIAGNOSTICS,
        label="Debug tick",
        summary="Shortest gap between -debug's edits.",
        applies="from the next -debug",
        knob=config.debug_tick_secs,
        minimum=1.0,
        maximum=5.0,
    ),
    SettingSpec(
        key="debug-deadline",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.DIAGNOSTICS,
        label="Debug deadline",
        summary='How long a -debug block collects before "timed out".',
        applies="from the next -debug",
        knob=config.debug_deadline_secs,
        minimum=5.0,
        maximum=60.0,
        why_minimum="The database block alone can take about 4s.",
    ),
    SettingSpec(
        key="analytics-deadline",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SECONDS,
        group=SettingGroup.DIAGNOSTICS,
        label="Analytics deadline",
        summary="How long -analytics waits for its chart.",
        applies="from the next -analytics",
        knob=config.analytics_render_deadline_secs,
        minimum=10.0,
        maximum=120.0,
        why_minimum="The first chart after a restart takes about 6s.",
    ),
    SettingSpec(
        key="debug-default",
        aliases=(),
        scope=SettingScope.BOT,
        kind=SettingKind.SWITCH,
        group=SettingGroup.DIAGNOSTICS,
        label="Debug default",
        summary="Debug footer for servers that haven't chosen.",
        more="It lasts until the bot restarts.",
        applies="immediately",
        minimum=None,
        maximum=None,
        env="DEBUG_MODE",
    ),
)


def _fold(name: str) -> str:
    return name.casefold().replace("_", "-")


def _index(scope: SettingScope) -> Mapping[str, SettingSpec]:
    return MappingProxyType(
        {
            _fold(name): spec
            for spec in SETTINGS
            if spec.scope is scope
            for name in (spec.key, *spec.aliases)
        }
    )


_BY_NAME: Final[Mapping[SettingScope, Mapping[str, SettingSpec]]] = MappingProxyType(
    {scope: _index(scope) for scope in SettingScope}
)


_SERVER_BY_FIELD: Final[Mapping[str, SettingSpec]] = MappingProxyType(
    {
        spec.field: spec
        for spec in SETTINGS
        if spec.scope is SettingScope.SERVER and spec.field is not None
    }
)
# By variable: a handle's identity does not survive a reload of config.
_BY_KNOB: Final[Mapping[str, SettingSpec]] = MappingProxyType(
    {spec.knob.env: spec for spec in SETTINGS if spec.knob is not None}
)


def server_spec(field: ConfigFieldName) -> SettingSpec:
    """The server setting stored in `field`."""
    return _SERVER_BY_FIELD[field]


def knob_spec(knob: config.AnyKnob) -> SettingSpec:
    """The bot setting that overrides `knob`."""
    return _BY_KNOB[knob.env]


def named(token: str, scope: SettingScope) -> SettingSpec | None:
    """The setting a key or alias names in one scope, folded as find() folds it;
    never a close match."""
    return _BY_NAME[scope].get(_fold(token))


def followed_knob(spec: SettingSpec) -> config.AnyKnob | None:
    """The bot knob a server setting runs on while unset: the one the bot setting
    of the same key overrides. None for a bot setting, or a server one without."""
    if spec.scope is not SettingScope.SERVER:
        return None
    bot = named(spec.key, SettingScope.BOT)
    return bot.knob if bot is not None else None


# ── Values: bounds, rendering and conversion to what is stored ──────────────


def bound(value: Bound | None) -> float | None:
    """A static bound's value now: a callable is evaluated at the call."""
    return value() if callable(value) else value


def to_stored(spec: SettingSpec, value: float) -> float:
    """A value in the spec's unit as its field stores it: volume is 0.0–1.0."""
    return value / 100 if spec.kind is SettingKind.PERCENT else value


def from_stored(spec: SettingSpec, stored: float) -> float:
    """round(), not int(): int(0.29 * 100) is 28."""
    return round(stored * 100) if spec.kind is SettingKind.PERCENT else stored


def format_value(spec: SettingSpec, value: SettingValue) -> str:
    """Exactly one rendering per kind, and every one parses back to `value`."""
    match spec.kind:
        case SettingKind.DURATION:
            return fmt_duration(int(value))
        case SettingKind.SECONDS:
            return fmt_seconds(float(value))
        case SettingKind.SECONDS_OR_OFF:
            return "off" if value == OFF_SECS else fmt_seconds(float(value))
        case SettingKind.PERCENT:
            return f"{int(value)}%"
        case SettingKind.SWITCH:
            return "on" if value else "off"
        case SettingKind.TIMEZONE | SettingKind.CHOICE:
            return str(value)
        case SettingKind.COUNT:
            return str(int(value))


def in_bounds(spec: SettingSpec, value: SettingValue) -> bool:
    """The one bounds test. A server spec asks its field's CONFIG_DOMAIN, which
    every stored value also passes through on read; a bot spec compares against its
    static bounds. Chained comparisons, so NaN is never in bounds."""
    if spec.kind not in _NUMERIC_KINDS:
        return True
    if isinstance(value, (bool, str)):
        return False
    if spec.kind is SettingKind.COUNT and not isinstance(value, int):
        return False
    if spec.scope is SettingScope.SERVER:
        if spec.field is None or not is_config_field(spec.field):
            return False
        return CONFIG_DOMAIN[spec.field].admits(to_stored(spec, value))
    lo, hi = bound(spec.minimum), bound(spec.maximum)
    return (
        math.isfinite(value)
        and (lo is None or lo <= value)
        and (hi is None or value <= hi)
    )


class RefusalReason(Enum):
    """Recorded on the span as `settings.refused`; the text never is. The parse
    returns the first eight; the command adds the rest."""

    TOO_MUCH = "too_much"
    BAD_SHAPE = "bad_shape"
    OUT_OF_RANGE = "out_of_range"
    UNKNOWN_KEY = "unknown_key"
    RESET_WITHOUT_KEY = "reset_without_key"
    WRONG_SCOPE = "wrong_scope"
    TIMEZONE_REDIRECT = "timezone_redirect"
    FIXED_OFFSET = "fixed_offset"
    DM_NEEDS_BOT = "dm_needs_bot"
    NO_PERMISSION = "no_permission"
    OPERATOR_ONLY = "operator_only"
    OPERATOR_UNCONFIRMED = "operator_unconfirmed"
    OVERRIDES_IGNORED = "overrides_ignored"
    # A bullet-shaped message whose parse was refused: nothing is sent.
    BULLET_SHAPE = "bullet_shape"


@dataclass(frozen=True, slots=True, kw_only=True)
class Refusal:
    reason: RefusalReason
    text: str
    spec: SettingSpec | None = None
    # Which bound an out-of-range value missed.
    side: Literal["minimum", "maximum"] | None = None
    # The scope the request named; None when it was refused before the scope word.
    scope: SettingScope | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Parsed:
    value: SettingValue


def _range_text(spec: SettingSpec, lo: float | None, hi: float | None) -> str:
    if lo is not None and hi is not None:
        text = f"between **{format_value(spec, lo)}** and **{format_value(spec, hi)}**"
    elif lo is not None:
        text = f"at least **{format_value(spec, lo)}**"
    else:
        text = f"at most **{format_value(spec, hi if hi is not None else 0)}**"
    return text + (", or `off`" if spec.kind is SettingKind.SECONDS_OR_OFF else "")


def _out_of_range(
    spec: SettingSpec,
    side: Literal["minimum", "maximum"],
    lo: float | None,
    hi: float | None,
    *,
    binding: float | None = None,
) -> Refusal:
    """`binding`: the write-only bound on `side` the value missed, when it is that
    side's binding bound."""
    why_write = spec.why_write_minimum if side == "minimum" else spec.why_write_maximum
    text = f"**{spec.label}** has to be {_range_text(spec, lo, hi)}"
    if binding is not None and why_write is not None:
        bold = f"**{format_value(spec, binding)}**"
        text += f" here: {why_write.format(bound=bold)}."
    else:
        why = spec.why_minimum if side == "minimum" else spec.why_maximum
        text += f". {why}" if why else "."
    return Refusal(reason=RefusalReason.OUT_OF_RANGE, text=text, spec=spec, side=side)


def _typeable(spec: SettingSpec, value: float, *, up: bool) -> float:
    """`value` rounded to the finest step the grammar takes for this kind, a
    hundredth of a second or one whole unit, toward the inside of the range. Taken
    to nine decimals first, so a bound that is already a step, like 3.6, whose
    float lies just past it, is not moved one step inward."""
    scale = 100 if spec.kind in (SettingKind.SECONDS, SettingKind.SECONDS_OR_OFF) else 1
    scaled = Fraction(f"{value:.9f}") * scale
    return (math.ceil(scaled) if up else math.floor(scaled)) / scale


def write_range(spec: SettingSpec) -> tuple[float | None, float | None]:
    """The range a write may take now: the static bounds, narrowed by any write-only
    bound, whose value follows another setting. lo > hi when that setting's value
    leaves no room. Each write-only bound is rounded to a value that can be typed."""
    lo, hi = bound(spec.minimum), bound(spec.maximum)
    if spec.write_minimum is not None:
        floor = _typeable(spec, spec.write_minimum(), up=True)
        lo = floor if lo is None else max(lo, floor)
    if spec.write_maximum is not None:
        ceiling = _typeable(spec, spec.write_maximum(), up=False)
        hi = ceiling if hi is None else min(hi, ceiling)
    return lo, hi


def _no_room_why(spec: SettingSpec, lo: float, hi: float) -> str:
    """Why another setting's value leaves a write no range: the write-only bound
    that crossed the static range, rendered."""
    static_lo, static_hi = bound(spec.minimum), bound(spec.maximum)
    if spec.why_write_minimum is not None and (static_hi is None or lo > static_hi):
        return spec.why_write_minimum.format(bound=f"**{format_value(spec, lo)}**")
    if spec.why_write_maximum is not None and (static_lo is None or hi < static_lo):
        return spec.why_write_maximum.format(bound=f"**{format_value(spec, hi)}**")
    return "another setting leaves it no range"


def check_write(spec: SettingSpec, value: SettingValue) -> Refusal | None:
    """in_bounds, then the write-only bounds that follow another setting. A
    refusal names the range a write may take, write-only bounds included."""
    lo, hi = bound(spec.minimum), bound(spec.maximum)
    write_lo, write_hi = write_range(spec)
    if isinstance(value, (bool, str)) or (
        spec.kind is SettingKind.SECONDS_OR_OFF and value == OFF_SECS
    ):
        if in_bounds(spec, value):
            return None
        return _out_of_range(spec, "maximum", write_lo, write_hi)
    if write_lo is not None and write_hi is not None and write_lo > write_hi:
        return Refusal(
            reason=RefusalReason.OUT_OF_RANGE,
            text=(
                f"**{spec.label}** can't be changed right now: "
                f"{_no_room_why(spec, write_lo, write_hi)}."
            ),
            spec=spec,
            side="minimum" if lo is None or write_lo > lo else "maximum",
        )
    if in_bounds(spec, value):
        # In the static range, so a miss here is the write-only bound's.
        if write_lo is not None and value < write_lo:
            return _out_of_range(spec, "minimum", write_lo, write_hi, binding=write_lo)
        if write_hi is not None and value > write_hi:
            return _out_of_range(spec, "maximum", write_lo, write_hi, binding=write_hi)
        return None
    if lo is not None and value < lo:
        dynamic = write_lo if write_lo is not None and write_lo > lo else None
        return _out_of_range(spec, "minimum", write_lo, write_hi, binding=dynamic)
    dynamic = (
        write_hi if write_hi is not None and hi is not None and write_hi < hi else None
    )
    return _out_of_range(spec, "maximum", write_lo, write_hi, binding=dynamic)


# ── The duration grammar ──────────────────────────────────────────────────────
# Nothing reaches Fraction() or int() before its whole value has matched: \d and
# str.isdecimal() both accept '٣', and float() takes '1_000', '1e3', 'inf' and
# surrounding whitespace. fullmatch, because `$` also matches before a trailing
# newline.

_FLAGS: Final = re.ASCII | re.IGNORECASE
_NUMBER: Final = r"\d{1,6}(?:\.\d{1,2})?"
_SECONDS_RE: Final = re.compile(_NUMBER, _FLAGS)
_CLOCK_MS_RE: Final = re.compile(r"(\d{1,5}):([0-5]\d)", _FLAGS)
_CLOCK_HMS_RE: Final = re.compile(r"(\d{1,3}):([0-5]\d):([0-5]\d)", _FLAGS)
# h, then m, then s, each at most once, an optional space before and between.
_UNITS_RE: Final = re.compile(
    rf"(?:(?P<h>{_NUMBER}) ?(?:h|hrs?|hours?))?"
    rf"(?: ?(?P<m>{_NUMBER}) ?(?:m|mins?|minutes?))?"
    rf"(?: ?(?P<s>{_NUMBER}) ?(?:s|secs?|seconds?))?",
    _FLAGS,
)
# A units value with its seconds unit left off: `5m30` means `5:30` or `5m30s`.
_MINUTES_THEN_BARE_RE: Final = re.compile(
    r"(\d{1,5}) ?(?:m|mins?|minutes?) ?([0-5]?\d)", _FLAGS
)
_PERCENT_RE: Final = re.compile(r"(\d{1,3})%?", _FLAGS)
_COUNT_RE: Final = re.compile(r"\d{1,4}", _FLAGS)

_SWITCH_WORDS: Final[Mapping[str, bool]] = MappingProxyType(
    {
        "on": True,
        "true": True,
        "enable": True,
        "yes": True,
        "off": False,
        "false": False,
        "disable": False,
        "no": False,
    }
)


def _seconds_total(value: str) -> Fraction | None:
    """Any duration-grammar shape as exact seconds, or None when none matches."""
    if _SECONDS_RE.fullmatch(value):
        return Fraction(value)
    if match := _CLOCK_HMS_RE.fullmatch(value):
        h, m, s = (int(part) for part in match.groups())
        return Fraction(h * 3600 + m * 60 + s)
    if match := _CLOCK_MS_RE.fullmatch(value):
        m, s = (int(part) for part in match.groups())
        return Fraction(m * 60 + s)
    match = _UNITS_RE.fullmatch(value)
    if match is None or not any(match.group(unit) for unit in "hms"):
        return None
    return sum(
        (
            Fraction(match.group(unit) or 0) * scale
            for unit, scale in (("h", 3600), ("m", 60), ("s", 1))
        ),
        Fraction(0),
    )


def _example_seconds(spec: SettingSpec) -> int:
    """A value a write takes now, for a bad-shape hint: the middle of the range, in
    whole minutes once that is past two of them."""
    lo, hi = write_range(spec)
    if lo is None or hi is None or lo > hi:
        return 90
    middle = (lo + hi) / 2
    return round(middle / 60) * 60 if middle >= 120 else max(1, round(middle))


def _units_text(secs: int) -> str:
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    parts = [f"{n}{unit}" for n, unit in ((h, "h"), (m, "m"), (s, "s")) if n]
    return "".join(parts) or "0s"


def _duration_shape_refusal(spec: SettingSpec, value: str) -> Refusal:
    if match := _MINUTES_THEN_BARE_RE.fullmatch(value):
        m, s = int(match.group(1)), int(match.group(2))
        examples = f"`{m}:{s:02d}` or `{m}m{s}s`"
    elif spec.kind is SettingKind.DURATION:
        secs = _example_seconds(spec)
        examples = f"`{fmt_duration(secs)}` or `{_units_text(secs)}`"
    else:
        secs = _example_seconds(spec)
        examples = f"`{secs}` or `{secs}s`"
    if spec.kind is SettingKind.DURATION:
        text = f"**{spec.label}** takes a duration like {examples}."
    elif spec.kind is SettingKind.SECONDS_OR_OFF:
        text = f"**{spec.label}** takes seconds, like {examples}, or `off`."
    else:
        text = f"**{spec.label}** takes seconds, like {examples}."
    return Refusal(reason=RefusalReason.BAD_SHAPE, text=text, spec=spec)


def _parse_time(spec: SettingSpec, value: str) -> Parsed | Refusal:
    if spec.kind is SettingKind.SECONDS_OR_OFF and value.casefold() == "off":
        return Parsed(value=OFF_SECS)
    total = _seconds_total(value)
    if total is None or (total * 100).denominator != 1:
        return _duration_shape_refusal(spec, value)
    if spec.kind is SettingKind.DURATION and total.denominator != 1:
        example = _example_seconds(spec)
        return Refusal(
            reason=RefusalReason.BAD_SHAPE,
            text=(
                f"**{spec.label}** takes whole seconds, like `{_units_text(example)}` "
                f"or `{fmt_duration(example)}`."
            ),
            spec=spec,
        )
    seconds = float(total)
    if spec.kind is SettingKind.SECONDS_OR_OFF and seconds == OFF_SECS:
        # `0` could mean "at once" as easily as "never", so off has one spelling.
        return _out_of_range(spec, "minimum", bound(spec.minimum), bound(spec.maximum))
    return Parsed(value=seconds)


def _parse_percent(spec: SettingSpec, value: str) -> Parsed | Refusal:
    if match := _PERCENT_RE.fullmatch(value):
        return Parsed(value=int(match.group(1)))
    lo, hi = bound(spec.minimum), bound(spec.maximum)
    return Refusal(
        reason=RefusalReason.BAD_SHAPE,
        text=f"**{spec.label}** is a percentage from {int(lo or 0)} to {int(hi or 100)}, like `80`.",
        spec=spec,
    )


def _parse_count(spec: SettingSpec, value: str) -> Parsed | Refusal:
    if _COUNT_RE.fullmatch(value):
        return Parsed(value=int(value))
    lo, hi = bound(spec.minimum), bound(spec.maximum)
    span = f" from {int(lo)} to {int(hi)}" if lo is not None and hi is not None else ""
    return Refusal(
        reason=RefusalReason.BAD_SHAPE,
        text=f"**{spec.label}** takes a whole number{span}, like `{int(lo or 1)}`.",
        spec=spec,
    )


def _parse_switch(spec: SettingSpec, value: str) -> Parsed | Refusal:
    choice = _SWITCH_WORDS.get(value.casefold())
    if choice is not None:
        return Parsed(value=choice)
    return Refusal(
        reason=RefusalReason.BAD_SHAPE,
        text=f"**{spec.label}** takes `on` or `off`.",
        spec=spec,
    )


# ── Timezones ───────────────────────────────────────────────────────────────────

# An Area/City name is accepted when its first segment is one of these, and so are
# UTC and GMT. Everything else is refused, including names a host's own tz directory
# adds: available_timezones() walks TZPATH as well as tzdata.
_ZONE_AREAS: Final = frozenset(
    {
        "Africa",
        "America",
        "Antarctica",
        "Arctic",
        "Asia",
        "Atlantic",
        "Australia",
        "Europe",
        "Indian",
        "Pacific",
    }
)
_BARE_ZONES: Final = frozenset({"UTC", "GMT"})
# With spaces and underscores removed first. Etc/GMT+5 is five hours BEHIND UTC.
_FIXED_OFFSET_RE: Final = re.compile(
    r"(?:etc/)?(?:gmt|utc|uct)?[+-]\d{1,2}(?::?\d{2})?", _FLAGS
)


@dataclass(frozen=True, slots=True, kw_only=True)
class TimezoneRedirect:
    targets: tuple[str, ...]
    # synonym: another name for UTC or GMT. legacy: an old name with the same
    # rules as its target. abbreviation: a label, not a place.
    reason: Literal["synonym", "legacy", "abbreviation"]


def _synonym(target: str) -> TimezoneRedirect:
    return TimezoneRedirect(targets=(target,), reason="synonym")


def _legacy(target: str) -> TimezoneRedirect:
    return TimezoneRedirect(targets=(target,), reason="legacy")


def _abbreviation(*targets: str) -> TimezoneRedirect:
    return TimezoneRedirect(targets=targets, reason="abbreviation")


# Every name tzdata carries outside the ten areas that is not UTC, GMT, Factory or a
# fixed offset has an entry, and common abbreviations tzdata lacks have one too.
TIMEZONE_REDIRECTS: Final[Mapping[str, TimezoneRedirect]] = MappingProxyType(
    {
        "Etc/GMT": _synonym("GMT"),
        "Etc/GMT0": _synonym("GMT"),
        "Etc/Greenwich": _synonym("GMT"),
        "GMT0": _synonym("GMT"),
        "Greenwich": _synonym("GMT"),
        "Etc/UTC": _synonym("UTC"),
        "Etc/UCT": _synonym("UTC"),
        "Etc/Universal": _synonym("UTC"),
        "Etc/Zulu": _synonym("UTC"),
        "UCT": _synonym("UTC"),
        "Universal": _synonym("UTC"),
        "Zulu": _synonym("UTC"),
        "Brazil/Acre": _legacy("America/Rio_Branco"),
        "Brazil/DeNoronha": _legacy("America/Noronha"),
        "Brazil/East": _legacy("America/Sao_Paulo"),
        "Brazil/West": _legacy("America/Manaus"),
        "Canada/Atlantic": _legacy("America/Halifax"),
        "Canada/Central": _legacy("America/Winnipeg"),
        "Canada/Eastern": _legacy("America/Toronto"),
        "Canada/Mountain": _legacy("America/Edmonton"),
        "Canada/Newfoundland": _legacy("America/St_Johns"),
        "Canada/Pacific": _legacy("America/Vancouver"),
        "Canada/Saskatchewan": _legacy("America/Regina"),
        "Canada/Yukon": _legacy("America/Whitehorse"),
        "Chile/Continental": _legacy("America/Santiago"),
        "Chile/EasterIsland": _legacy("Pacific/Easter"),
        "Cuba": _legacy("America/Havana"),
        "Egypt": _legacy("Africa/Cairo"),
        "Eire": _legacy("Europe/Dublin"),
        "GB": _legacy("Europe/London"),
        "GB-Eire": _legacy("Europe/London"),
        "Hongkong": _legacy("Asia/Hong_Kong"),
        "Iceland": _legacy("Atlantic/Reykjavik"),
        "Iran": _legacy("Asia/Tehran"),
        "Israel": _legacy("Asia/Jerusalem"),
        "Jamaica": _legacy("America/Jamaica"),
        "Japan": _legacy("Asia/Tokyo"),
        "Kwajalein": _legacy("Pacific/Kwajalein"),
        "Libya": _legacy("Africa/Tripoli"),
        "Mexico/BajaNorte": _legacy("America/Tijuana"),
        "Mexico/BajaSur": _legacy("America/Mazatlan"),
        "Mexico/General": _legacy("America/Mexico_City"),
        "NZ": _legacy("Pacific/Auckland"),
        "NZ-CHAT": _legacy("Pacific/Chatham"),
        "Navajo": _legacy("America/Denver"),
        "PRC": _legacy("Asia/Shanghai"),
        "Poland": _legacy("Europe/Warsaw"),
        "Portugal": _legacy("Europe/Lisbon"),
        "ROC": _legacy("Asia/Taipei"),
        "ROK": _legacy("Asia/Seoul"),
        "Singapore": _legacy("Asia/Singapore"),
        "Turkey": _legacy("Europe/Istanbul"),
        "US/Alaska": _legacy("America/Anchorage"),
        "US/Aleutian": _legacy("America/Adak"),
        "US/Arizona": _legacy("America/Phoenix"),
        "US/Central": _legacy("America/Chicago"),
        "US/East-Indiana": _legacy("America/Indiana/Indianapolis"),
        "US/Eastern": _legacy("America/New_York"),
        "US/Hawaii": _legacy("Pacific/Honolulu"),
        "US/Indiana-Starke": _legacy("America/Indiana/Knox"),
        "US/Michigan": _legacy("America/Detroit"),
        "US/Mountain": _legacy("America/Denver"),
        "US/Pacific": _legacy("America/Los_Angeles"),
        "US/Samoa": _legacy("Pacific/Pago_Pago"),
        "W-SU": _legacy("Europe/Moscow"),
        # In tzdata, as fixed offsets or POSIX rules.
        "CET": _abbreviation("Europe/Paris"),
        "CST6CDT": _abbreviation("America/Chicago"),
        "EET": _abbreviation("Europe/Athens"),
        "EST": _abbreviation("America/New_York"),
        "EST5EDT": _abbreviation("America/New_York"),
        "HST": _abbreviation("Pacific/Honolulu"),
        "MET": _abbreviation("Europe/Paris"),
        "MST": _abbreviation("America/Denver", "America/Phoenix"),
        "MST7MDT": _abbreviation("America/Denver"),
        "PST8PDT": _abbreviation("America/Los_Angeles"),
        "WET": _abbreviation("Europe/Lisbon"),
        # Not in tzdata.
        "PST": _abbreviation("America/Los_Angeles"),
        "PDT": _abbreviation("America/Los_Angeles"),
        "MDT": _abbreviation("America/Denver"),
        "CST": _abbreviation("America/Chicago", "Asia/Shanghai", "America/Havana"),
        "CDT": _abbreviation("America/Chicago"),
        "EDT": _abbreviation("America/New_York"),
        "AKST": _abbreviation("America/Anchorage"),
        "AKDT": _abbreviation("America/Anchorage"),
        "AST": _abbreviation("America/Halifax", "Asia/Riyadh"),
        "ADT": _abbreviation("America/Halifax"),
        "NST": _abbreviation("America/St_Johns"),
        "NDT": _abbreviation("America/St_Johns"),
        "BST": _abbreviation("Europe/London", "Asia/Dhaka"),
        "IST": _abbreviation("Asia/Kolkata", "Europe/Dublin", "Asia/Jerusalem"),
        "CEST": _abbreviation("Europe/Paris"),
        "EEST": _abbreviation("Europe/Athens"),
        "WEST": _abbreviation("Europe/Lisbon"),
        "MSK": _abbreviation("Europe/Moscow"),
        "JST": _abbreviation("Asia/Tokyo"),
        "KST": _abbreviation("Asia/Seoul"),
        "HKT": _abbreviation("Asia/Hong_Kong"),
        "SGT": _abbreviation("Asia/Singapore"),
        "AEST": _abbreviation("Australia/Sydney"),
        "AEDT": _abbreviation("Australia/Sydney"),
        "ACST": _abbreviation("Australia/Adelaide"),
        "ACDT": _abbreviation("Australia/Adelaide"),
        "AWST": _abbreviation("Australia/Perth"),
        "NZST": _abbreviation("Pacific/Auckland"),
        "NZDT": _abbreviation("Pacific/Auckland"),
        "SAST": _abbreviation("Africa/Johannesburg"),
        "WAT": _abbreviation("Africa/Lagos"),
        "CAT": _abbreviation("Africa/Maputo"),
        "EAT": _abbreviation("Africa/Nairobi"),
    }
)
_REDIRECT_KEYS: Final[Mapping[str, str]] = MappingProxyType(
    {name.casefold(): name for name in TIMEZONE_REDIRECTS}
)


@lru_cache(maxsize=1)
def _zone_index() -> Mapping[str, str]:
    """Every accepted zone by its casefolded name. Built on first use, never at
    import: it walks the tz database, and a pool worker re-imports this module."""
    return MappingProxyType(
        {
            name.casefold(): name
            for name in guild_state._known_zones()
            if name in _BARE_ZONES
            or ("/" in name and name.partition("/")[0] in _ZONE_AREAS)
        }
    )


@lru_cache(maxsize=1)
def _city_index() -> Mapping[str, tuple[str, ...]]:
    """Every accepted area/city zone by its casefolded last segment. A city can
    have more than one: tzdata keeps old names such as `Asia/Istanbul` beside
    `Europe/Istanbul`."""
    cities: dict[str, list[str]] = {}
    for zone in sorted(_zone_index().values()):
        if "/" in zone:
            cities.setdefault(zone.rsplit("/", 1)[-1].casefold(), []).append(zone)
    return MappingProxyType({city: tuple(zones) for city, zones in cities.items()})


def warm_timezones() -> None:
    """Build the zone indexes ahead of the first -settings timezone, off the event
    loop. Never raises: a failure leaves the build to that first call."""
    try:
        _city_index()
    except Exception as e:  # noqa: BLE001 — a warm-up, retried by the first lookup
        log.warning(f"settings: timezone index not warmed: {e!r}")


def _quote_list(names: tuple[str, ...]) -> str:
    quoted = [f"`{name}`" for name in names]
    return (
        quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} or {quoted[-1]}"
    )


def _redirect_refusal(spec: SettingSpec, name: str) -> Refusal:
    redirect = TIMEZONE_REDIRECTS[name]
    target = redirect.targets[0]
    use = f"Use `-settings timezone {target}`."
    if len(redirect.targets) > 1:
        text = f"`{name}` is used by more than one place. Use {_quote_list(redirect.targets)}."
    elif redirect.reason == "synonym":
        text = f"`{name}` is another name for `{target}`. {use}"
    elif redirect.reason == "legacy":
        text = f"`{name}` is an old name for `{target}`. {use}"
    else:
        text = f"`{name}` is an abbreviation, not a place. {use}"
    return Refusal(reason=RefusalReason.TIMEZONE_REDIRECT, text=text, spec=spec)


def _parse_choice(spec: SettingSpec, value: str) -> Parsed | Refusal:
    """One of the spec's `choices`, folded like every other value the grammar
    reads. The refusal names them all: there are never many, and a user who
    misspelled one should not have to ask what the others are."""
    folded = value.strip().casefold()
    for choice in spec.choices:
        if choice.casefold() == folded:
            return Parsed(value=choice)
    return Refusal(
        reason=RefusalReason.BAD_SHAPE,
        text=f"`{spec.key}` takes {_quote_list(spec.choices)}.",
        spec=spec,
    )


def _parse_timezone(spec: SettingSpec, value: str) -> Parsed | Refusal:
    folded = value.strip().replace(" ", "_").casefold()
    if _FIXED_OFFSET_RE.fullmatch(folded.replace("_", "")):
        return Refusal(
            reason=RefusalReason.FIXED_OFFSET,
            text=(
                "Fixed UTC offsets aren't accepted: they ignore daylight saving. Use a "
                "city, like `-settings timezone Asia/Kolkata`, or `UTC`."
            ),
            spec=spec,
        )
    if (canonical := _zone_index().get(folded)) is not None:
        return Parsed(value=canonical)
    if (redirect := _REDIRECT_KEYS.get(folded)) is not None:
        return _redirect_refusal(spec, redirect)
    if (cities := _city_index().get(folded)) is not None:
        return Refusal(
            reason=RefusalReason.BAD_SHAPE,
            text=f"Timezones are named by area and city. Did you mean {_quote_list(cities)}?",
            spec=spec,
        )
    return Refusal(
        reason=RefusalReason.BAD_SHAPE,
        text=(
            "That isn't a timezone the bot knows. Use a city name like `Europe/London` "
            "or `America/New_York`, or `UTC`."
        ),
        spec=spec,
    )


def parse_value(spec: SettingSpec, value: str) -> Parsed | Refusal:
    """One value, which must match its kind's grammar in full, then the bounds."""
    match spec.kind:
        case SettingKind.DURATION | SettingKind.SECONDS | SettingKind.SECONDS_OR_OFF:
            result = _parse_time(spec, value)
        case SettingKind.PERCENT:
            result = _parse_percent(spec, value)
        case SettingKind.COUNT:
            result = _parse_count(spec, value)
        case SettingKind.SWITCH:
            result = _parse_switch(spec, value)
        case SettingKind.TIMEZONE:
            result = _parse_timezone(spec, value)
        case SettingKind.CHOICE:
            result = _parse_choice(spec, value)
    if isinstance(result, Refusal):
        return result
    refusal = check_write(spec, result.value)
    if refusal is None:
        return result
    if spec.kind is SettingKind.DURATION and value.isascii() and value.isdigit():
        # A duration's range prints as a clock, which hides that a bare number is
        # seconds. The hint names the minutes only when they would be accepted.
        n = int(value)
        if check_write(spec, float(n * 60)) is None:
            refusal = replace(
                refusal,
                text=f"{refusal.text} `{n}` is read as seconds; `{n}m` is {n} {pluralize(n, 'minute')}.",
            )
    return refusal


# ── Keys and requests ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, kw_only=True)
class Suggestion:
    """No setting has that name; `name` is the closest setting's card name, if any."""

    name: str | None


def card_name(spec: SettingSpec) -> str:
    """The name the cards print for a setting: a server setting's label with
    dashes, which invariant 12 makes one of its names, and a bot setting's key."""
    if spec.scope is SettingScope.SERVER:
        return spec.label.casefold().replace(" ", "-")
    return spec.key


# A bot setting by its environment variable, folded as names are: the operator's
# other word for it, which is suggested rather than accepted.
_BOT_BY_ENV: Final[Mapping[str, SettingSpec]] = MappingProxyType(
    {
        _fold(spec.env): spec
        for spec in SETTINGS
        if spec.scope is SettingScope.BOT and spec.env is not None
    }
)


def find(token: str, scope: SettingScope) -> SettingSpec | Suggestion:
    """A key or alias in one scope, with case and `_`/`-` folded. The suggestion
    comes from that scope only, so a typo never names a bot key to a server."""
    if (spec := named(token, scope)) is not None:
        return spec
    names = _BY_NAME[scope]
    folded = _fold(token)
    if scope is SettingScope.BOT and (by_env := _BOT_BY_ENV.get(folded)) is not None:
        return Suggestion(name=card_name(by_env))
    close = difflib.get_close_matches(folded, list(names), n=1)
    return Suggestion(name=card_name(names[close[0]]) if close else None)


def wrong_scope_text(spec: SettingSpec, *, operator: bool) -> str:
    """For a name that exists only in the other scope; the caller knows who asked."""
    if spec.scope is SettingScope.SERVER:
        name = card_name(spec)
        return f"`{name}` is set per server. Use `-settings {name}` in that server."
    if operator:
        return f"`{spec.key}` is bot-wide. Use `-settings bot {spec.key}` to see or change it."
    return (
        f"`{spec.key}` is a bot-wide setting, which only the bot's operator can change. "
        "Run `-settings` for this server's."
    )


def is_bullet_shaped(tail: str) -> bool:
    """Whitespace between the prefix and the command word, as in a markdown list
    item (`- settings page is broken`), which discord.py still dispatches."""
    return tail[:1].isspace()


class SettingsAction(Enum):
    SHOW = "show"
    DETAIL = "detail"
    SET = "set"
    RESET = "reset"


@dataclass(frozen=True, slots=True, kw_only=True)
class SettingsRequest:
    scope: SettingScope
    action: SettingsAction
    spec: SettingSpec | None = None
    value: SettingValue | None = None


# The longest real request, `timezone America/Argentina/ComodRivadavia`, is 41.
_MAX_REQUEST_CHARS: Final = 100
_KEY_SEPARATORS: Final = ("=", ":")

_TOO_MUCH: Final = Refusal(
    reason=RefusalReason.TOO_MUCH,
    text=(
        "That's more than `-settings` understands. Use one line, "
        "`-settings <setting> <value>`, e.g. `-settings volume 80`."
    ),
)
# The example names a setting of the scope asked about.
_RESET_WITHOUT_KEY: Final[dict[SettingScope, Refusal]] = {
    SettingScope.SERVER: Refusal(
        reason=RefusalReason.RESET_WITHOUT_KEY,
        text="Say which setting to reset, like `-settings volume reset`.",
    ),
    SettingScope.BOT: Refusal(
        reason=RefusalReason.RESET_WITHOUT_KEY,
        text="Say which bot setting to reset, like `-settings bot heartbeat reset`.",
    ),
}


def _undash(token: str) -> str:
    """The token without one or two leading dashes; a token of dashes alone, or
    with more than two, is left as it is and matches nothing."""
    body = token.lstrip(DASHES)
    return body if body and len(token) - len(body) <= 2 else token


def _is_reset_word(token: str) -> bool:
    folded = token.casefold()
    return folded in ("reset", "default") or _undash(token).casefold() == "reset"


def _unknown_key(scope: SettingScope, suggestion: Suggestion) -> Refusal:
    listing = "`-settings bot`" if scope is SettingScope.BOT else "`-settings`"
    hint = f" — did you mean `{suggestion.name}`?" if suggestion.name else "."
    return Refusal(
        reason=RefusalReason.UNKNOWN_KEY,
        text=f"There's no setting by that name{hint} Run {listing} for the list.",
    )


def _lookup(key: str, scope: SettingScope) -> SettingSpec | Refusal:
    found = find(key, scope)
    if isinstance(found, SettingSpec):
        return found
    other = SettingScope.BOT if scope is SettingScope.SERVER else SettingScope.SERVER
    if (spec := named(key, other)) is not None:
        return Refusal(
            reason=RefusalReason.WRONG_SCOPE,
            text=wrong_scope_text(spec, operator=False),
            spec=spec,
        )
    return _unknown_key(scope, found)


def _shape_accepted(spec: SettingSpec, value: str) -> bool:
    result = parse_value(spec, value)
    return isinstance(result, Parsed) or result.reason is not RefusalReason.BAD_SHAPE


def parse_settings_args(arg: str, *, tail: str) -> SettingsRequest | Refusal:
    """One `-settings` invocation. `arg` is the consume-rest argument; `tail` is the
    message after the prefix, because discord.py strips a line break between the
    command word and `arg`. A request is one line, and every word must be used."""
    if len(tail.strip().splitlines()) > 1:
        return _TOO_MUCH
    arg = arg.strip()
    if not arg:
        return SettingsRequest(scope=SettingScope.SERVER, action=SettingsAction.SHOW)
    if len(arg) > _MAX_REQUEST_CHARS:
        return _TOO_MUCH

    tokens = arg.split()
    # One `set` among the first two words, when something follows it.
    for i in range(min(2, len(tokens) - 1)):
        if _undash(tokens[i]).casefold() == "set":
            del tokens[i]
            break
    scope = SettingScope.SERVER
    if tokens and _undash(tokens[0]).casefold() == "bot":
        scope, tokens = SettingScope.BOT, tokens[1:]
    result = _parse_scoped(tokens, scope)
    return replace(result, scope=scope) if isinstance(result, Refusal) else result


def _unbracketed(words: list[str]) -> list[str]:
    """A value copied off a card with its `<…>` still around it: one pair, opening
    on the first word and closing on that word or a later one. Words after the
    pair stay, so a value with words left over is still refused as too much."""
    if not words or not words[0].startswith("<"):
        return words
    close = next((i for i, word in enumerate(words) if word.endswith(">")), None)
    if close is None:
        return words
    inside = words[: close + 1]
    inside[0] = inside[0][1:]
    inside[close] = inside[close][:-1]
    return [word for word in inside if word] + words[close + 1 :]


def _parse_scoped(tokens: list[str], scope: SettingScope) -> SettingsRequest | Refusal:
    """The words after the scope: a key, then nothing, a reset word or a value."""
    if not tokens:
        return SettingsRequest(scope=scope, action=SettingsAction.SHOW)

    # `reset <setting>`: the one other word order accepted.
    if _is_reset_word(tokens[0]):
        if len(tokens) == 1:
            return _RESET_WITHOUT_KEY[scope]
        if len(tokens) > 2:
            return _TOO_MUCH
        spec = _lookup(_undash(tokens[1]), scope)
        if isinstance(spec, Refusal):
            return spec
        return SettingsRequest(scope=scope, action=SettingsAction.RESET, spec=spec)

    # `volume=50`, `volume: 50`, `volume = 50`: the key splits at its first separator.
    key_token, rest = _undash(tokens[0]), tokens[1:]
    cut = min(
        (key_token.find(sep) for sep in _KEY_SEPARATORS if sep in key_token), default=-1
    )
    if cut >= 0:
        key_token, remainder = key_token[:cut], key_token[cut + 1 :]
        if remainder:
            rest = [remainder, *rest]
    if rest and rest[0] in _KEY_SEPARATORS:
        rest = rest[1:]

    spec = _lookup(key_token, scope)
    if isinstance(spec, Refusal):
        return spec
    if not rest:
        return SettingsRequest(scope=scope, action=SettingsAction.DETAIL, spec=spec)
    if _is_reset_word(rest[0]):
        if len(rest) > 1:
            return _TOO_MUCH
        return SettingsRequest(scope=scope, action=SettingsAction.RESET, spec=spec)

    joiner = "_" if spec.kind is SettingKind.TIMEZONE else " "
    rest = _unbracketed(rest)
    result = parse_value(spec, joiner.join(rest))
    if isinstance(result, Parsed):
        return SettingsRequest(
            scope=scope, action=SettingsAction.SET, spec=spec, value=result.value
        )
    # Not a value, but one once trailing words are dropped: words left over. A
    # whole value refused for its range or its zone keeps that refusal.
    if result.reason is RefusalReason.BAD_SHAPE and any(
        _shape_accepted(spec, joiner.join(rest[:n])) for n in range(1, len(rest))
    ):
        return _TOO_MUCH
    return result


# ── What a setting accepts ──────────────────────────────────────────────────────


def allowed_text(spec: SettingSpec, *, now: bool = False) -> str:
    """What a spec accepts, as the cards and the detail view print it. A write-time
    bound follows another setting's current value, so only `now` (a render at the
    call) applies it; otherwise this is the static range."""
    match spec.kind:
        case SettingKind.SWITCH:
            return "on or off"
        case SettingKind.TIMEZONE:
            return "a city like Europe/London, or UTC"
        case SettingKind.CHOICE:
            return _quote_list(spec.choices)
    lo, hi = write_range(spec) if now else (bound(spec.minimum), bound(spec.maximum))
    lo, hi = lo or 0, hi or 0
    if lo > hi:
        return f"none right now: {_no_room_why(spec, lo, hi)}"
    off = " or off" if spec.kind is SettingKind.SECONDS_OR_OFF else ""
    return f"{format_value(spec, lo)}–{format_value(spec, hi)}{off}"


# ── Bot settings: the operator's overrides of config's accessors ─────────────

# Every Redis call a settings path awaits runs under this. The pool has no
# socket_timeout, so a Redis that accepts connections and then stops answering
# would otherwise hold the caller for good.
CONFIG_IO_TIMEOUT_SECS: Final[float] = 2.0

# The bot specs stored in bot:{application_id}:config: every one but debug-default.
_STORED_BOT_SPECS: Final[tuple[SettingSpec, ...]] = tuple(
    spec for spec in SETTINGS if spec.scope is SettingScope.BOT and spec.knob
)


async def _bounded[T](call: Awaitable[T], fallback: T, *, timed_out: str = "") -> T:
    """`call` under CONFIG_IO_TIMEOUT_SECS, or `fallback` once it outlives that,
    logging `timed_out` when given. The stores themselves never raise."""
    try:
        async with asyncio.timeout(CONFIG_IO_TIMEOUT_SECS):
            return await call
    except TimeoutError:
        if timed_out:
            log.warning(timed_out)
        return fallback


def _set_knob(knob: config.AnyKnob, value: SettingValue) -> None:
    """knob.set_override, cast from the registry's value union for the type
    checker; the handle refuses a value of the wrong type at run time."""
    cast(config.Knob[float], knob).set_override(cast(float, value))


@dataclass(frozen=True, slots=True, kw_only=True)
class BotWriteResult:
    # False: stored bot settings are ignored, and nothing changed.
    applied: bool
    # The store call returned True inside CONFIG_IO_TIMEOUT_SECS. False is "not
    # confirmed", not "not written": a pipeline sends before it reads replies.
    persisted: bool
    # The override in force immediately before this write; None while the knob
    # ran on its environment baseline.
    previous: Optional[float]


class BotSettings:
    """The operator's bot-wide settings for this process. hydrate() applies what
    bot:{application_id}:config holds; write() and write_reset() store one setting
    there and apply it, and apply() and reset() change one in memory alone.
    debug-default is never stored: it is held here, so a cog reload can hand it to
    the new cog's DebugSettings. The one src/ caller of a knob's set_override and
    clear_override. Built in setup_hook.
    See docs/ARCHITECTURE.md#settings-resolution."""

    def __init__(
        self,
        bot: commands.Bot | commands.AutoShardedBot,
        *,
        redis: Optional[aioredis.Redis],
        ignore_stored: bool,
    ) -> None:
        self._bot = bot
        self._redis = redis
        # BOT_SETTINGS_OVERRIDES=ignore: the key is never read, and a stored
        # setting cannot be changed.
        self.ignore_stored = ignore_stored
        # False until a read of the key succeeded, or there is none to make.
        self.hydrated = False
        self._debug_default: Optional[bool] = None
        # apply() and reset() stamp their knob, so a hydrate whose read straddled
        # one leaves that knob as the command set it.
        self._seq = 0
        self._changed_at: dict[str, int] = {}
        # One stored write at a time, so Redis and the override end on the same
        # last write.
        self._write_lock = asyncio.Lock()
        # Knobs whose last write or reset did not reach Redis.
        self._unpersisted: set[str] = set()

    def _debug_settings(self) -> Optional[DebugSettings]:
        # Looked up at call time, so a reloaded cog is the one that receives it.
        return getattr(self._bot.get_cog("MusicBot"), "debug_settings", None)

    def _stamp(self, knob: config.AnyKnob) -> None:
        self._seq += 1
        self._changed_at[knob.env] = self._seq

    def apply(self, spec: SettingSpec, value: SettingValue) -> bool:
        """Make `value` this process's setting. False, with nothing changed, for a
        stored setting while stored ones are ignored. A value the registry refuses
        raises ValueError: every caller has already refused it as input."""
        if spec.scope is not SettingScope.BOT or not in_bounds(spec, value):
            raise ValueError(f"{spec.key}={value!r} is not a bot setting value")
        if spec.knob is None:
            if not isinstance(value, bool):
                raise TypeError(f"{spec.key} takes on or off; got {value!r}")
            self._debug_default = value
            if (debug_settings := self._debug_settings()) is not None:
                debug_settings.set_default_override(value)
            return True
        if self.ignore_stored:
            return False
        knob = self._stored(spec)
        _set_knob(knob, value)
        self._stamp(knob)
        return True

    def reset(self, spec: SettingSpec) -> bool:
        """Return the setting to its environment value (debug-default: to
        DEBUG_MODE). False, with nothing changed, as for apply()."""
        if spec.scope is not SettingScope.BOT:
            raise ValueError(f"{spec.key} is not a bot setting")
        if spec.knob is None:
            self._debug_default = None
            if (debug_settings := self._debug_settings()) is not None:
                debug_settings.set_default_override(None)
            return True
        if self.ignore_stored:
            return False
        knob = self._stored(spec)
        knob.clear_override()
        self._stamp(knob)
        return True

    def is_persisted(self, spec: SettingSpec) -> bool:
        """False while the setting's last write or reset had not reached Redis."""
        return spec.env not in self._unpersisted

    @property
    def unread(self) -> bool:
        """True while stored overrides may exist that no read has applied yet."""
        return not self.hydrated and self._redis is not None and not self.ignore_stored

    def unsaved(self) -> frozenset[str]:
        """The keys of the settings whose last write or reset had not reached Redis."""
        return frozenset(
            spec.key for spec in _STORED_BOT_SPECS if spec.env in self._unpersisted
        )

    def _stored(self, spec: SettingSpec) -> config.AnyKnob:
        """The knob a stored bot setting overrides; every bot spec but
        debug-default has one (registry invariant 10)."""
        if spec.scope is not SettingScope.BOT or spec.knob is None:
            raise ValueError(f"{spec.key} is not a stored bot setting")
        return spec.knob

    async def _stored_change(
        self,
        spec: SettingSpec,
        call: Callable[[BotConfigStore], Awaitable[bool]],
        change: Callable[[], object],
    ) -> BotWriteResult:
        """write()'s and write_reset()'s order: under the write lock, the store
        call, bounded, then the in-memory change, marked unsaved when the call was
        not confirmed. While stored settings are ignored, nothing."""
        knob = self._stored(spec)
        if self.ignore_stored:
            return BotWriteResult(
                applied=False, persisted=False, previous=knob.override()
            )
        async with self._write_lock:
            previous = knob.override()
            application_id = self._bot.application_id
            persisted = False
            if self._redis is not None and application_id is not None:
                persisted = await _bounded(
                    call(BotConfigStore(self._redis, application_id)),
                    False,
                    timed_out="bot config write timed out; not confirmed",
                )
            change()
            if persisted:
                self._unpersisted.discard(knob.env)
            else:
                self._unpersisted.add(knob.env)
            return BotWriteResult(applied=True, persisted=persisted, previous=previous)

    async def write(self, spec: SettingSpec, value: SettingValue) -> BotWriteResult:
        """Store `value` in bot:{application_id}:config, then apply it. The store
        call comes first, under CONFIG_IO_TIMEOUT_SECS; one that is not confirmed
        still applies, marked unsaved until a later write or reset lands. While
        stored settings are ignored it makes no store call and changes nothing."""
        field = self._stored(spec).field
        if not in_bounds(spec, value) or isinstance(value, (bool, str)):
            raise ValueError(f"{spec.key}={value!r} is not a bot setting value")
        return await self._stored_change(
            spec,
            lambda store: store.update_config({field: value}),
            lambda: self.apply(spec, value),
        )

    async def write_reset(self, spec: SettingSpec) -> BotWriteResult:
        """Delete the stored value, then return the knob to its environment
        value, in write()'s order. An unconfirmed delete still resets this process;
        the stored value can return at the next start."""
        field = self._stored(spec).field
        return await self._stored_change(
            spec,
            lambda store: store.reset_config_fields(field),
            lambda: self.reset(spec),
        )

    def reapply_debug_default(self, debug_settings: DebugSettings) -> None:
        """Give a newly loaded cog this session's debug-default."""
        if self._debug_default is not None:
            debug_settings.set_default_override(self._debug_default)

    async def hydrate_until_read(self) -> None:
        """hydrate(), repeated with the guild retry's backoff while its read fails,
        so Redis down at boot does not leave the stored overrides unapplied for the
        life of the process. Returns early without an application id, which READY
        supplies."""
        delay = _HYDRATE_RETRY_FIRST_SECS
        while True:
            await self.hydrate()
            if not self.unread or self._bot.application_id is None:
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, _HYDRATE_RETRY_MAX_SECS)

    async def hydrate(self) -> None:
        """Apply every stored override, reading under CONFIG_IO_TIMEOUT_SECS.
        Never raises. A failed read leaves every knob on its environment value
        and `hydrated` False, for hydrate_until_read to retry. A knob changed while
        the read ran, or whose last write or reset did not reach Redis, keeps its
        value. A
        stored value outside the registry's current bounds is skipped with a
        WARNING, never applied: the key outlives builds, and its bounds can change
        between them."""
        application_id = self._bot.application_id
        if self.hydrated or self._redis is None or application_id is None:
            return
        key = BOT_CONFIG_KEY.format(application_id=application_id)
        if self.ignore_stored:
            log.warning(
                f"BOT_SETTINGS_OVERRIDES=ignore: {key} is not read, so every bot "
                "setting runs on its environment or code value"
            )
            self.hydrated = True
            return
        started = self._seq
        stored = await _bounded(
            BotConfigStore(self._redis, application_id).read_config(), None
        )
        if stored is None:
            log.warning(
                f"bot settings unavailable ({key} could not be read); running on "
                "environment values"
            )
            return
        applied: list[str] = []
        for spec in _STORED_BOT_SPECS:
            if spec.knob is None:
                continue
            knob = spec.knob
            value = stored.get(knob.field)
            if (
                value is None
                or self._changed_at.get(knob.env, 0) > started
                or knob.env in self._unpersisted
            ):
                continue
            if not in_bounds(spec, value):
                log.warning(
                    f"bot setting {spec.key}={value!r} in {key} is outside "
                    f"{allowed_text(spec)}; ignored"
                )
                continue
            _set_knob(knob, value)
            shown = f"{spec.key}={format_value(spec, value)}"
            applied.append(shown)
            if env_value := (os.environ.get(knob.env) or "").strip():
                log.warning(
                    f"bot setting {shown} ({key}) overrides {knob.env}={env_value}; "
                    f"undo with -settings bot {spec.key} reset, just bot-settings "
                    f"reset {application_id}, or BOT_SETTINGS_OVERRIDES=ignore"
                )
        if applied:
            log.info(f"bot settings applied from {key}: {', '.join(applied)}")
        self.hydrated = True


# ── Server settings: the guild:{id}:config cache and its one writer ──────────

# One frozenset per shape of known fields, a subset of ALL_CONFIG_FIELDS, shared by
# every entry.
_KNOWN_SHAPES: Final[dict[frozenset[str], frozenset[str]]] = {
    ALL_CONFIG_FIELDS: ALL_CONFIG_FIELDS
}
_UNSET_CONFIG: Final = GuildConfig()
_HYDRATE_RETRY_FIRST_SECS: Final[float] = 1.0
_HYDRATE_RETRY_MAX_SECS: Final[float] = 60.0
# Keys the orphan sweep deletes per start at most; the rest wait for the next.
_ORPHAN_SWEEP_MAX: Final[int] = 500


class WriteMode(Enum):
    SET = "set"  # overwrite the field
    SEED = "seed"  # volume only, HSETNX: restore's one-release legacy migration


@dataclass(frozen=True, slots=True, kw_only=True)
class WriteResult:
    # False: refused (the guild was forgotten, a SEED was superseded or did not
    # persist), and nothing changed.
    applied: bool
    # The store call returned True inside CONFIG_IO_TIMEOUT_SECS. False is "not
    # confirmed", not "not written": a pipeline sends before it reads replies.
    persisted: bool
    # The cached config immediately before this commit.
    previous: Optional[GuildConfig]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Entry:
    config: GuildConfig
    # The fields a successful read or a write has covered; the rest read as unset.
    known: frozenset[str]


_EMPTY: Final = _Entry(config=_UNSET_CONFIG, known=ALL_CONFIG_FIELDS)


class _GuildLock:
    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


class _SettingsBot(Protocol):
    @property
    def application_id(self) -> Optional[int]: ...
    def is_closed(self) -> bool: ...


class _SettingsPlayer(Protocol):
    volume: float
    timezone: ZoneInfo
    loudness: LoudnessMode


class _SettingsCog(Protocol):
    """What GuildSettings reads off the cog, each at call time."""

    @property
    def redis(self) -> Optional[aioredis.Redis]: ...
    @property
    def mps(self) -> Mapping[int, _SettingsPlayer]: ...
    @property
    def debug_settings(self) -> DebugSettings: ...
    @property
    def bot(self) -> _SettingsBot: ...


class GuildSettings:
    """Every server's guild:{id}:config, cached, and the only writer of that key.

    Hot paths read synchronously (peek and the accessors) and never await. Three
    readers fill the cache — a restore's snapshot (seed), the startup pass
    (hydrate) and the -settings command (load) — and every write, reset and forget
    goes through here, serialized per guild. One sequence counter stamps each
    committed (guild, field), and a read skips a field stamped after it began, so a
    read that straddles a write never undoes it. debug_mode is projected into
    DebugSettings. See docs/ARCHITECTURE.md#settings-resolution."""

    def __init__(self, cog: _SettingsCog) -> None:
        self._cog = cog
        self._entries: dict[int, _Entry] = {}
        self._seq = 0
        self._stamps: dict[tuple[int, str], int] = {}
        self._forgotten_at: dict[int, int] = {}
        # (guild, field) pairs whose last write did not reach Redis.
        self._unpersisted: set[tuple[int, str]] = set()
        # The `started` value of every open reading(), counted.
        self._readers: dict[int, int] = {}
        self._locks: dict[int, _GuildLock] = {}
        self._loads: dict[int, asyncio.Task[Optional[GuildConfig]]] = {}

    # ── Synchronous reads ─────────────────────────────────────────────────────

    def peek(self, guild_id: int) -> Optional[GuildConfig]:
        """The cached config, or None when nothing is cached. A field no read or
        write has covered reads as unset."""
        entry = self._entries.get(guild_id)
        return entry.config if entry is not None else None

    def is_complete(self, guild_id: int) -> bool:
        """True once a successful read has covered every field."""
        entry = self._entries.get(guild_id)
        return entry is not None and entry.known == ALL_CONFIG_FIELDS

    def is_persisted(self, guild_id: int, field: str) -> bool:
        """False while the field's last write had not reached Redis."""
        return (guild_id, field) not in self._unpersisted

    def unsaved(self, guild_id: int) -> frozenset[str]:
        """The guild's fields whose last write had not reached Redis."""
        return frozenset(
            field
            for field in ALL_CONFIG_FIELDS
            if not self.is_persisted(guild_id, field)
        )

    # The accessors: synchronous and total. An unread or unset field is the
    # default; a stored value already passed CONFIG_DOMAIN when it was parsed.

    def _cached(self, guild_id: int) -> GuildConfig:
        # A guild with nothing cached reads as all-unset.
        return self._entries.get(guild_id, _EMPTY).config

    def idle_timeout_secs(self, guild_id: int) -> float:
        """How long the playback loop waits for the next song before leaving."""
        value = self._cached(guild_id).idle_timeout_secs
        return DEFAULT_IDLE_TIMEOUT_SECS if value is None else value

    def alone_timeout_secs(self, guild_id: int) -> float:
        """How long the bot waits alone in its voice channel before leaving."""
        value = self._cached(guild_id).alone_timeout_secs
        return DEFAULT_ALONE_TIMEOUT_SECS if value is None else value

    def np_refresh_secs(self, guild_id: int) -> float:
        """How often the Now Playing bar moves: the bot's value while unset, and
        never faster than it. The bot's value is read at the call."""
        bot = config.now_playing_update_interval_secs()
        value = self._cached(guild_id).np_refresh_secs
        return bot if value is None else max(value, bot)

    def slow_notice_secs(self, guild_id: int) -> Optional[float]:
        """How long a -play's lookup runs before the notice posts; None when this
        server turned it off. The bot's value, read at the call, while unset."""
        value = self._cached(guild_id).slow_notice_secs
        if value is None:
            return config.play_slow_notice_secs()
        # OFF_SECS is falsy and set: compare, never test truthiness.
        return None if value == OFF_SECS else value

    def queue_progress_delay_secs(self, guild_id: int) -> float:
        """How long a playlist lookup runs before its card appears. The bot's
        value, read at the call, while unset."""
        value = self._cached(guild_id).queue_progress_delay_secs
        return config.queue_progress_delay_secs() if value is None else value

    # ── Stamps and registrations ──────────────────────────────────────────────

    @contextmanager
    def reading(self) -> Iterator[int]:
        """Register a read. Yields `started`, the counter's value now: a write that
        commits later stamps above it. Enter it immediately before the read and
        stay inside until the last use of `started`, so pruning keeps every stamp
        it will be compared with."""
        started = self._seq
        self._readers[started] = self._readers.get(started, 0) + 1
        try:
            yield started
        finally:
            if (remaining := self._readers[started] - 1) > 0:
                self._readers[started] = remaining
            else:
                del self._readers[started]
            self._prune()

    def _prune(self) -> None:
        """Drop the stamps and forgets no registered read could see: an absent one
        compares as never set, which is what `stamp > started` already answers for
        every stamp at or below the lowest open `started`, and for any later read."""
        if not self._readers:
            # Every stamp and forget is at or below _seq.
            self._stamps.clear()
            self._forgotten_at.clear()
            return
        low = min(self._readers)
        if self._stamps:
            self._stamps = {k: v for k, v in self._stamps.items() if v > low}
        if self._forgotten_at:
            self._forgotten_at = {
                g: v for g, v in self._forgotten_at.items() if v > low
            }

    def _require_open(self, started: int) -> None:
        if started not in self._readers:
            raise ValueError(f"{started} is not an open reading() registration")

    def _store_entry(
        self, guild_id: int, config: GuildConfig, known: frozenset[str]
    ) -> None:
        known = _KNOWN_SHAPES.setdefault(known, known)
        if known is ALL_CONFIG_FIELDS and config == _UNSET_CONFIG:
            self._entries[guild_id] = _EMPTY
        else:
            self._entries[guild_id] = _Entry(config=config, known=known)

    # ── Reads into the cache ──────────────────────────────────────────────────

    def _merge(
        self,
        guild_id: int,
        config: GuildConfig,
        started: int,
        choices: Optional[dict[int, Optional[bool]]] = None,
    ) -> frozenset[str]:
        """The merge every reader shares. Nothing for a guild forgotten since the
        read began; otherwise every field not stamped since, and not marked
        unpersisted — an unsaved write keeps its value until a later write reaches
        Redis. Returns the accepted fields. An accepted debug_mode is projected
        at once, or added to `choices` for the caller to apply in one batch."""
        if self._forgotten_at.get(guild_id, 0) > started:
            return frozenset()
        if not self._stamps and not self._unpersisted:
            accepted = ALL_CONFIG_FIELDS
        else:
            accepted = frozenset(
                field
                for field in ALL_CONFIG_FIELDS
                if self._stamps.get((guild_id, field), 0) <= started
                and (guild_id, field) not in self._unpersisted
            )
        if not accepted:
            return accepted
        if accepted == ALL_CONFIG_FIELDS:
            # Every field comes from `config`, whatever the entry held.
            self._store_entry(guild_id, config, ALL_CONFIG_FIELDS)
        else:
            entry = self._entries.get(guild_id)
            base = entry.config if entry is not None else _UNSET_CONFIG
            merged = replace(
                base, **{field: getattr(config, field) for field in accepted}
            )
            known = accepted if entry is None else entry.known | accepted
            self._store_entry(guild_id, merged, known)
        if ConfigField.DEBUG_MODE in accepted:
            if choices is None:
                self._cog.debug_settings.apply_choices({guild_id: config.debug_mode})
            else:
                choices[guild_id] = config.debug_mode
        return accepted

    def seed(
        self, guild_id: int, config: GuildConfig, *, started: int
    ) -> frozenset[str]:
        """Merge a restore snapshot's config, read inside reading() as `started`.
        Returns the accepted fields: restore assigns volume and timezone, and
        migrates the legacy volume, only for those."""
        self._require_open(started)
        return self._merge(guild_id, config, started)

    async def hydrate(self, guild_ids: Iterable[int]) -> set[int]:
        """One bounded read of every guild's config, merged. Returns the guilds it
        could not read (a failed or timed-out batch, or the guild's own error
        reply); none without Redis."""
        redis = self._cog.redis
        ids = list(guild_ids)
        if redis is None or not ids:
            return set()
        read: set[int] = set()
        with self.reading() as started:
            # A batch is merged before the next is read, so no stretch without an
            # await parses and merges more than one batch's guilds.
            async with aclosing(
                iter_guild_configs(redis, ids, batch_timeout=CONFIG_IO_TIMEOUT_SECS)
            ) as batches:
                async for configs in batches:
                    choices: dict[int, Optional[bool]] = {}
                    for guild_id, stored in configs.items():
                        self._merge(guild_id, stored, started, choices)
                    if choices:
                        self._cog.debug_settings.apply_choices(choices)
                    read.update(configs)
        return set(ids) - read

    async def retry_hydrate(self, omitted: set[int]) -> None:
        """Re-read the guilds a hydrate left out, backing off, until none is left.
        A guild a seed or load completed meanwhile, or one forgotten since this
        began, drops out: re-reading a departed guild would re-cache it."""
        pending = set(omitted)
        delay = _HYDRATE_RETRY_FIRST_SECS
        with self.reading() as created:
            while pending:
                await asyncio.sleep(delay)
                delay = min(delay * 2, _HYDRATE_RETRY_MAX_SECS)
                pending = {
                    guild_id
                    for guild_id in pending
                    if not self.is_complete(guild_id)
                    and self._forgotten_at.get(guild_id, 0) <= created
                }
                if pending:
                    pending = await self.hydrate(pending)

    async def load(self, guild_id: int) -> Optional[GuildConfig]:
        """The guild's merged config, read now; None when the read failed or timed
        out, which caches nothing. For the -settings command only. Concurrent
        callers share one read, and cancelling one does not cancel it for the rest."""
        job = self._loads.get(guild_id)
        if job is None:
            job = asyncio.ensure_future(self._load(guild_id))
            self._loads[guild_id] = job
            job.add_done_callback(lambda done: self._finish_load(guild_id, done))
        return await asyncio.shield(job)

    def _finish_load(
        self, guild_id: int, done: asyncio.Task[Optional[GuildConfig]]
    ) -> None:
        if self._loads.get(guild_id) is done:
            del self._loads[guild_id]

    async def _load(self, guild_id: int) -> Optional[GuildConfig]:
        redis = self._cog.redis
        if redis is None:
            return None
        with self.reading() as started:
            stored = await _bounded(
                GuildRedisStore(redis, guild_id).read_config(), None
            )
            if stored is None:
                return None
            self._merge(guild_id, stored, started)
        return self.peek(guild_id)

    # ── The write path ────────────────────────────────────────────────────────

    @asynccontextmanager
    async def _guild_lock(self, guild_id: int) -> AsyncIterator[None]:
        """Per-guild, created on demand and dropped when its last user leaves. Every
        waiter holds the same Lock: an entry deleted under a waiter would let the
        next caller build a second Lock and run beside it."""
        entry = self._locks.get(guild_id)
        if entry is None:
            entry = self._locks[guild_id] = _GuildLock()
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self._locks[guild_id]

    async def _store_io(
        self, guild_id: int, call: Callable[[GuildRedisStore], Awaitable[bool]]
    ) -> bool:
        """One store call under CONFIG_IO_TIMEOUT_SECS; False without Redis or on
        a timeout. The store itself never raises (@_guild_op)."""
        redis = self._cog.redis
        if redis is None:
            return False
        return await _bounded(
            call(GuildRedisStore(redis, guild_id)),
            False,
            timed_out=f"[guild:{guild_id}] config write timed out; not confirmed",
        )

    async def write(
        self,
        guild_id: int,
        change: GuildConfig,
        *,
        mode: WriteMode = WriteMode.SET,
        since: Optional[int] = None,
        player: Optional[_SettingsPlayer] = None,
    ) -> WriteResult:
        """Set the one field `change` sets: the store call, then a synchronous
        commit that stamps it, updates the cache, marks it unpersisted when the
        call was not confirmed, projects debug_mode and assigns the live player's
        volume or timezone. `player` defaults to the guild's registered player.

        SEED (volume only) is restore's migration: `since` is restore's open
        registration, and a volume write or reset stamped after it refuses the
        seed. A SEED that did not persist changes nothing, so the next restore
        retries it. `change` setting anything but exactly one field raises."""
        stored = change.to_redis()
        name = next(iter(stored), None)
        if len(stored) != 1 or name is None or not is_config_field(name):
            raise ValueError(f"a write sets exactly one config field; got {stored}")
        if mode is WriteMode.SEED:
            if name != ConfigField.VOLUME or since is None:
                raise ValueError("SEED writes volume, with `since`")
            self._require_open(since)
        elif since is not None:
            raise ValueError("`since` is for SEED")
        if name == ConfigField.TIMEZONE and not valid_timezone(stored[name]):
            raise ValueError(f"{stored[name]!r} is not a zone this host knows")
        writer = self._cog.bot.application_id
        with self.reading() as started:
            async with self._guild_lock(guild_id):
                previous = self.peek(guild_id)
                if self._forgotten_at.get(guild_id, 0) > started or (
                    since is not None
                    and self._stamps.get((guild_id, ConfigField.VOLUME), 0) > since
                ):
                    return WriteResult(
                        applied=False, persisted=False, previous=previous
                    )
                persisted = await self._store_io(
                    guild_id,
                    lambda store: self._dispatch(store, change, mode, writer),
                )
                if mode is WriteMode.SEED and not persisted:
                    return WriteResult(
                        applied=False, persisted=False, previous=previous
                    )
                self._commit(
                    guild_id,
                    name,
                    getattr(change, name),
                    persisted=persisted,
                    live=mode is WriteMode.SET,
                    player=player,
                )
                return WriteResult(applied=True, persisted=persisted, previous=previous)

    async def reset(
        self,
        guild_id: int,
        field: ConfigFieldName,
        *,
        player: Optional[_SettingsPlayer] = None,
    ) -> WriteResult:
        """Delete one stored choice, on write's order. volume also clears the legacy
        :state copy. The live player returns to the default volume or zone."""
        with self.reading() as started:
            async with self._guild_lock(guild_id):
                previous = self.peek(guild_id)
                if self._forgotten_at.get(guild_id, 0) > started:
                    return WriteResult(
                        applied=False, persisted=False, previous=previous
                    )
                persisted = await self._store_io(
                    guild_id, lambda store: self._dispatch_reset(store, field)
                )
                self._commit(
                    guild_id, field, None, persisted=persisted, live=True, player=player
                )
                return WriteResult(applied=True, persisted=persisted, previous=previous)

    async def forget(self, guild_id: int) -> bool:
        """Delete a departed guild's config and everything cached for it, under the
        guild's lock. Returns whether the DELETE was confirmed. A read that began
        before this, and a write queued behind it, are refused."""
        async with self._guild_lock(guild_id):
            persisted = await self._store_io(
                guild_id, lambda store: store.clear_config()
            )
            self._seq += 1
            self._forgotten_at[guild_id] = self._seq
            self._entries.pop(guild_id, None)
            for field in ALL_CONFIG_FIELDS:
                self._stamps.pop((guild_id, field), None)
                self._unpersisted.discard((guild_id, field))
            self._cog.debug_settings.drop(guild_id)
            self._prune()
            return persisted

    @staticmethod
    async def _dispatch(
        store: GuildRedisStore,
        change: GuildConfig,
        mode: WriteMode,
        writer: Optional[int],
    ) -> bool:
        """The one store method each field writes through."""
        if change.volume is not None:
            if mode is WriteMode.SEED:
                return await store.migrate_volume(change.volume, writer=writer)
            return await store.set_volume(change.volume, writer=writer)
        if change.timezone is not None:
            return await store.set_timezone(change.timezone, writer=writer)
        if change.debug_mode is not None:
            return await store.set_debug_mode(change.debug_mode, writer=writer)
        return await store.update_config(change, writer=writer)

    @staticmethod
    async def _dispatch_reset(store: GuildRedisStore, field: ConfigFieldName) -> bool:
        if field == ConfigField.VOLUME:
            return await store.reset_volume()
        return await store.reset_config_fields(field)

    def _commit(
        self,
        guild_id: int,
        field: str,
        value: Optional[bool | float | str],
        *,
        persisted: bool,
        live: bool,
        player: Optional[_SettingsPlayer],
    ) -> None:
        """Synchronous, so nothing interleaves: a restore's gate reads the stamp,
        and the live assignment lands with it."""
        self._seq += 1
        self._stamps[(guild_id, field)] = self._seq
        entry = self._entries.get(guild_id)
        base = entry.config if entry is not None else _UNSET_CONFIG
        known = (entry.known if entry is not None else frozenset()) | {field}
        self._store_entry(guild_id, replace(base, **{field: value}), known)
        if persisted:
            self._unpersisted.discard((guild_id, field))
        else:
            self._unpersisted.add((guild_id, field))
        if field == ConfigField.DEBUG_MODE:
            self._cog.debug_settings.apply_choices(
                {guild_id: value if isinstance(value, bool) else None}
            )
        if live:
            target = player if player is not None else self._cog.mps.get(guild_id)
            if target is not None and field == ConfigField.VOLUME:
                target.volume = value if isinstance(value, float) else DEFAULT_VOLUME
            elif target is not None and field == ConfigField.TIMEZONE:
                zone = value if isinstance(value, str) else None
                target.timezone = GuildConfig(timezone=zone).tzinfo()
            elif target is not None and field == ConfigField.LOUDNESS:
                mode = value if isinstance(value, str) else None
                target.loudness = GuildConfig(loudness=mode).loudness_mode()
        self._prune()

    async def sweep_orphans(
        self, *, is_member: Callable[[int], bool], application_id: int
    ) -> None:
        """Forget the config of every guild this bot is no longer in and whose
        writer_app_id stamp is this application's: a guild removed while the bot
        was offline never raised on_guild_remove, and its key has no TTL. An
        unstamped key, or another application's sharing this Redis, is never
        deleted. Every call is bounded; at most _ORPHAN_SWEEP_MAX per run, and
        it stops at the first unconfirmed DELETE or when the bot closes. The
        caller runs it once per process, when the guild cache is complete.
        See docs/ARCHITECTURE.md#settings-resolution."""
        redis = self._cog.redis
        if redis is None:
            return
        listed = await scan_guild_config_ids(redis, timeout=CONFIG_IO_TIMEOUT_SECS)
        if listed is None:
            log.warning(
                "orphan config sweep: could not list the config keys; nothing "
                "removed, the next start retries"
            )
            return
        candidates = [guild_id for guild_id in listed if not is_member(guild_id)]
        writers = await read_config_writers(
            redis, candidates, batch_timeout=CONFIG_IO_TIMEOUT_SECS
        )
        owned = [g for g in candidates if writers.get(g) == application_id]
        removed = rejoined = 0
        for guild_id in owned[:_ORPHAN_SWEEP_MAX]:
            if self._cog.bot.is_closed():
                break
            # Re-checked at the delete: a guild re-added since the listing keeps it.
            if is_member(guild_id):
                rejoined += 1
                continue
            if not await self.forget(guild_id):
                break
            removed += 1
        log.info(
            f"orphan config sweep: removed {removed}; skipped "
            f"{len(candidates) - len(owned)} (no stamp, another application's, or "
            f"unread); {len(owned) - removed - rejoined} left for the next start"
        )

    async def aclose(self) -> None:
        """Cancel every load in flight: a merge landing after the cog unloads would
        project debug_mode into a DebugSettings whose sampler already stopped."""
        jobs = list(self._loads.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
