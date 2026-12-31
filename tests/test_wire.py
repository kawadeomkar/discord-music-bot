"""src.wire: the bytes the bot stores in Redis."""

import discord.utils
import pytest

from src import wire
from src.guild_state import (
    HistoryEntry,
    SongQueueEntry,
    parse_history_entry,
    read_queue_entry,
)

# What earlier builds stored, byte for byte. A queue entry is removed by value
# (LREM) and an upgrade keeps the queue, so one that re-encodes differently makes
# every removal log a divergence and rebuild the whole list.

_RESOLVED_GOLDEN = (
    '{"type":"qobj",'
    '"webpage_url":"https://www.youtube.com/watch?v=by4SYYWlhEs&list=RD/x",'
    '"title":"夜に駆ける / YOASOBI — “Racing” 🎵 \\\\ \\"quoted\\"\\ttab\\u0001ctl\u2028",'
    '"requester_id":146503163363459072,'
    '"ts":19,'
    '"user_input":"yoru ni kakeru <yoasobi>",'
    '"duration":261,'
    '"uploader":"YOASOBI",'
    '"thumbnail":"https://i.ytimg.com/vi_webp/by4SYYWlhEs/maxresdefault.webp",'
    '"persisted":true,'
    '"interjected":false,'
    '"is_resume":false,'
    '"start_paused":false,'
    '"queued_at":1798453559.0,'
    '"queue_position":3,'
    '"query_source":"search",'
    '"played_at":1798453560.2543511,'
    '"np_message_id":1587054686039711825,'
    '"np_channel_id":1586874790264963136,'
    '"np_dedicated":false,'
    '"source_id":"by4SYYWlhEs",'
    '"collection_id":"RD/x"}'
).encode()

# Unstamped: written before the identity fields existed, so it must still
# round-trip without them.
_SEARCH_GOLDEN = (
    '{"type":"qobj",'
    '"webpage_url":"",'
    '"title":"One More Time",'
    '"requester_id":null,'
    '"ts":null,'
    '"user_input":"https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV?si=abc",'
    '"duration":null,'
    '"uploader":null,'
    '"thumbnail":null,'
    '"persisted":false,'
    '"interjected":false,'
    '"is_resume":true,'
    '"start_paused":true,'
    '"queued_at":0.0,'
    '"queue_position":0,'
    '"query_source":"open.spotify.com",'
    '"played_at":0.0,'
    '"np_message_id":0,'
    '"np_channel_id":0,'
    '"np_dedicated":false,'
    '"ytsearch":"Daft Punk One More Time",'
    '"isrc":"GBDUW0000059",'
    '"resolved_term":"Daft Punk One More Time",'
    '"resolved_isrc":"GBDUW0000059",'
    '"resolved_secs":320}'
).encode()

_HISTORY_GOLDEN = (
    '{"guild_id":1586874789488889948,'
    '"title":"Ünïcödé 🎶 \\"x\\" \\\\ y",'
    '"webpage_url":"https://youtu.be/dQw4w9WgXcQ?t=42",'
    '"duration_secs":213,'
    '"played_secs":34,'
    '"requester_id":146503163363459072,'
    '"requester_name":"Omkar ✨",'
    '"thumbnail":"https://i.ytimg.com/vi/dQw4w9WgXcQ/hq720.jpg",'
    '"uploader":"Rick Astley",'
    '"played_at":1798453560.2543511,'
    '"message_id":1587054686039711825,'
    '"channel_id":1586874790264963136,'
    '"queued_at":1798453559.75,'
    '"queue_position":2,'
    '"query_source":"youtu.be"}'
).encode()

_RESOLVED = SongQueueEntry(
    webpage_url="https://www.youtube.com/watch?v=by4SYYWlhEs&list=RD/x",
    title='夜に駆ける / YOASOBI — “Racing” 🎵 \\ "quoted"\ttab\x01ctl\u2028',
    requester_id=146503163363459072,
    ts=19,
    user_input="yoru ni kakeru <yoasobi>",
    duration=261,
    uploader="YOASOBI",
    thumbnail="https://i.ytimg.com/vi_webp/by4SYYWlhEs/maxresdefault.webp",
    queued_at=1798453559.0,
    queue_position=3,
    query_source="search",
    played_at=1798453560.2543511,
    np_message_id=1587054686039711825,
    np_channel_id=1586874790264963136,
    source_id="by4SYYWlhEs",
    collection_id="RD/x",
)
_SEARCH = SongQueueEntry(
    webpage_url="",
    title="One More Time",
    requester_id=None,
    user_input="https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV?si=abc",
    persisted=False,
    is_resume=True,
    start_paused=True,
    query_source="open.spotify.com",
    search="Daft Punk One More Time",
    isrc="GBDUW0000059",
    resolved_term="Daft Punk One More Time",
    resolved_isrc="GBDUW0000059",
    resolved_secs=320,
)
_HISTORY = HistoryEntry(
    guild_id=1586874789488889948,
    title='Ünïcödé 🎶 "x" \\ y',
    webpage_url="https://youtu.be/dQw4w9WgXcQ?t=42",
    duration_secs=213,
    played_secs=34,
    requester_id=146503163363459072,
    requester_name="Omkar ✨",
    thumbnail="https://i.ytimg.com/vi/dQw4w9WgXcQ/hq720.jpg",
    uploader="Rick Astley",
    played_at=1798453560.2543511,
    message_id=1587054686039711825,
    channel_id=1586874790264963136,
    queued_at=1798453559.75,
    queue_position=2,
    query_source="youtu.be",
)


@pytest.mark.parametrize(
    ("entry", "golden"),
    [(_RESOLVED, _RESOLVED_GOLDEN), (_SEARCH, _SEARCH_GOLDEN)],
    ids=["resolved-stamped", "search-unstamped"],
)
def test_queue_entry_round_trips_the_stored_bytes(
    entry: SongQueueEntry, golden: bytes
) -> None:
    assert entry.to_redis() == golden
    assert read_queue_entry(golden) == (entry, "")


def test_history_entry_round_trips_the_stored_bytes() -> None:
    assert _HISTORY.to_redis() == _HISTORY_GOLDEN
    assert parse_history_entry(_HISTORY_GOLDEN) == _HISTORY


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), float("-inf"), "a\ud800b"],
    ids=["nan", "inf", "-inf", "lone-surrogate"],
)
def test_refuses_what_a_json_parser_would(value: object) -> None:
    with pytest.raises(ValueError):
        wire.dumps({"v": value})


def test_sort_keys_orders_nested_objects() -> None:
    blob = wire.dumps({"b": {"d": 1, "c": 2}, "a": [3]}, sort_keys=True)
    assert blob == b'{"a":[3],"b":{"c":2,"d":1}}'


def test_discord_py_runs_on_the_stdlib_codec() -> None:
    """discord.py encodes gateway traffic with orjson whenever it is importable.
    A failure means a dependency brought it back, or this venv predates its
    removal: `poetry sync --with test,lint,dev,mutation --extras charts`."""
    assert not discord.utils.HAS_ORJSON
