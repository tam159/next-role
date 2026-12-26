"""The week-long structural event log next to the 120 s stream cache.

A reopened thread, or a long run whose client rotates its stream, rebuilds
subagent activity from replayed events. The cache alone forgets them after two
minutes; the structural log keeps everything except chunked message streams.
"""

import pytest

from server.core_server import config, rds, streamer
from server.grpc_common.proto import core_api_pb2 as pb

TID = "t-1"


@pytest.mark.parametrize(
    "event",
    ["messages", "messages/partial", "messages/partial|tools:abc", "messages/metadata|tools:abc|x"],
)
def test_is_structural_excludes_message_chunks(event: str) -> None:
    assert streamer.is_structural(event, b"{}") is False


@pytest.mark.parametrize(
    "event",
    [
        "values",
        "updates",
        "tools|tools:abc",
        "lifecycle|tools:abc",
        "metadata",
        "error",
        "custom|tools:abc",
    ],
)
def test_is_structural_keeps_everything_else(event: str) -> None:
    assert streamer.is_structural(event, b"{}") is True


def test_is_structural_keeps_only_the_done_control_marker() -> None:
    assert streamer.is_structural("control", b"done") is True
    assert streamer.is_structural("control", b"ckpt:1f0:3") is False


def test_merge_replay_orders_by_id_and_prefers_the_cache_copy() -> None:
    log = [("5-0", "values", b"log", "r"), ("9-1", "tools", b"log", "r")]
    cache = [
        ("9-0", "messages/partial", b"chunk", "r"),
        ("9-1", "tools", b"cache", "r"),
        ("10-0", "values", b"c", "r"),
    ]

    merged = streamer.merge_replay(log, cache)

    assert [ev[0] for ev in merged] == ["5-0", "9-0", "9-1", "10-0"]
    assert merged[2][2] == b"cache"


def test_merge_replay_compares_ids_numerically() -> None:
    merged = streamer.merge_replay([("10-0", "values", b"", "r")], [("9-0", "values", b"", "r")])
    assert [ev[0] for ev in merged] == ["9-0", "10-0"]


def test_decode_frame_round_trip() -> None:
    sid, event, message = "1733000000000-7", "tools|tools:abc", b'{"a": 1}'
    frame = (
        bytes([1])
        + len(sid).to_bytes(2, "big")
        + len(event).to_bytes(2, "big")
        + sid.encode()
        + event.encode()
        + message
    )
    assert streamer.decode_frame(frame) == (sid, event, message)
    assert streamer.decode_frame(b"\x02junk") is None


class _FakeRedis:
    """Captures `eval` calls and serves scripted `xrange` pages per key."""

    def __init__(self, streams: dict[str, list] | None = None) -> None:
        self.streams = streams or {}
        self.evals: list[tuple] = []
        self.reads: list[str] = []

    async def eval(self, script: str, numkeys: int, *args: object) -> bytes:
        self.evals.append((script, numkeys, args))
        return b"7-0"

    async def xrange(self, key: str, start: str, end: str, count: int | None = None) -> list:
        self.reads.append(key)
        if start.startswith("("):
            after = streamer.id_key(start[1:])
            return [e for e in self.streams.get(key, []) if streamer.id_key(e[0].decode()) > after]
        return list(self.streams.get(key, []))

    async def hget(self, *_: object) -> None:
        return None


def _entry(sid: str, event: str, message: bytes = b"{}", run_id: str = "r") -> tuple[bytes, dict]:
    return (
        sid.encode(),
        {b"run_id": run_id.encode(), b"event": event.encode(), b"message": message},
    )


async def test_publish_appends_structural_events_to_the_log(monkeypatch) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr(rds, "client", lambda: fake)

    assert await streamer.publish(TID, "r", "tools|tools:abc", b"{}") == "7-0"
    await streamer.publish(TID, "r", "messages/partial|tools:abc", b"{}")

    (_, numkeys, args), (_, _, chunk_args) = fake.evals
    assert numkeys == 7
    assert args[5] == rds.keys.thread_events(TID)
    assert args[6] == rds.keys.run_deleted("r")
    # ARGV[7..9]: structural flag, log cap, log ttl
    assert args[-3:] == ("1", config.THREAD_EVENTS_MAXLEN, config.THREAD_EVENTS_TTL_SECS)
    assert chunk_args[-3] == "0"


def test_publish_script_logs_under_the_cache_entry_id() -> None:
    script = streamer._PUBLISH  # noqa: SLF001
    assert "redis.pcall('XADD', KEYS[6], 'MAXLEN', '~', ARGV[8], id," in script
    assert "redis.call('EXPIRE', KEYS[6], ARGV[9])" in script
    # Runs of a deleted thread no longer write to it.
    assert "if ARGV[7] == '1' and redis.call('EXISTS', KEYS[7]) == 0 then" in script


async def test_replay_thread_reads_the_log_before_the_cache(monkeypatch) -> None:
    keys = rds.keys
    fake = _FakeRedis(
        {
            keys.thread_events(TID): [_entry("5-0", "tools|tools:a"), _entry("9-0", "values")],
            keys.stream_cache(TID): [_entry("9-0", "values"), _entry("9-1", "messages/partial")],
        },
    )
    monkeypatch.setattr(rds, "client", lambda: fake)

    events = await streamer.replay_thread(TID, "-")

    assert [(ev[0], ev[1]) for ev in events] == [
        ("5-0", "tools|tools:a"),
        ("9-0", "values"),
        ("9-1", "messages/partial"),
    ]
    # Anything published mid-replay must land in the last read, and only the
    # cache holds every event.
    assert fake.reads.index(keys.thread_events(TID)) < fake.reads.index(keys.stream_cache(TID))


async def test_replay_thread_resumes_strictly_after_the_cursor(monkeypatch) -> None:
    keys = rds.keys
    fake = _FakeRedis({keys.thread_events(TID): [_entry("5-0", "values"), _entry("9-0", "values")]})
    monkeypatch.setattr(rds, "client", lambda: fake)

    assert [ev[0] for ev in await streamer.replay_thread(TID, "5-0")] == ["9-0"]


async def test_replay_thread_includes_the_pre_upgrade_log(monkeypatch) -> None:
    old = pb.StreamEvent(event_type="tools|tools:a", message=b'{"old": true}', run_id="r0")
    keys = rds.keys
    fake = _FakeRedis(
        {
            keys.thread_events_legacy(TID): [(b"3-0", {b"d": old.SerializeToString()})],
            keys.thread_events(TID): [_entry("5-0", "values")],
        },
    )
    monkeypatch.setattr(rds, "client", lambda: fake)

    events = await streamer.replay_thread(TID, "-")

    assert events[0] == ("3-0", "tools|tools:a", b'{"old": true}', "r0")
    assert [ev[0] for ev in events] == ["3-0", "5-0"]


async def test_replay_thread_survives_an_unreadable_pre_upgrade_log(monkeypatch) -> None:
    keys = rds.keys
    fake = _FakeRedis(
        {
            keys.thread_events_legacy(TID): [(b"3-0", {b"d": b"\xff\xff not a proto"})],
            keys.thread_events(TID): [_entry("5-0", "values")],
        },
    )
    monkeypatch.setattr(rds, "client", lambda: fake)

    assert [ev[0] for ev in await streamer.replay_thread(TID, "-")] == ["5-0"]
