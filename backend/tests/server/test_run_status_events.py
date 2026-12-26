"""Run status events and thread search filters in the core, without a database.

The behaviour that lives in SQL and Lua is covered by `test_core_data_plane.py`
(integration).
"""

import re
from pathlib import Path
from typing import Any

import meteorjson

from server.core_server import config, rds, runstatus, streamer
from server.core_server.servers import threads as threads_mod
from server.grpc_common.proto import core_api_pb2 as pb

CORE = Path(runstatus.__file__).parent
TID = "00000000-0000-0000-0000-00000000000a"


def test_every_run_status_write_counts_the_change() -> None:
    # `run.status_generation` orders the events: a write that skips it lets a
    # late event show the run going backwards.
    unmarked = []
    for path in CORE.rglob("*.py"):
        source = path.read_text()
        for match in re.finditer(r"UPDATE run SET ", source):
            # The rest of the statement, up to the call's closing line.
            statement = source[match.start() : match.start() + 420].split("RETURNING")[0]
            assignments = statement.split("WHERE run_id")[0]
            if re.search(r"(?<![a-z_])status = ", assignments) and "BUMP" not in assignments:
                unmarked.append(f"{path.name}: {assignments[:80]}")
    assert unmarked == []


async def test_status_events_are_thread_wide_and_sequenced(monkeypatch) -> None:
    published: list[tuple] = []

    async def fake_publish(*args: Any, publisher_id: str, seq: int) -> str:  # noqa: ANN401
        *head, message = args
        published.append((*head, meteorjson.loads(message), publisher_id, seq))
        return "1-0"

    monkeypatch.setattr(streamer, "publish", fake_publish)
    row = {"run_id": "r1", "thread_id": TID, "status": "running", "status_generation": 4}

    await runstatus.publish([row])
    await runstatus.publish_deleted([row])

    assert published == [
        (TID, None, "run_status", {"run_id": "r1", "status": "running"}, "run_status:r1", 4),
        (TID, None, "run_status", {"run_id": "r1", "status": "deleted"}, "run_status:r1", 5),
    ]


async def test_a_failed_status_event_does_not_fail_the_committed_change(monkeypatch) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    monkeypatch.setattr(streamer, "publish", broken)
    row = {"run_id": "r1", "thread_id": TID, "status": "success", "status_generation": 1}
    await runstatus.publish([row])


def test_status_events_are_kept_in_the_structural_log() -> None:
    assert streamer.is_structural("run_status", b"{}")


def _owner_filter() -> pb.AuthFilter:
    f = pb.AuthFilter()
    f.eq.CopyFrom(pb.EqAuthFilter(key="owner", match='"alice"'))
    return f


async def test_metadata_any_is_anded_with_the_owner_filter(grpc_context) -> None:
    request = pb.SearchThreadsRequest(
        filters=[_owner_filter()],
        metadata_any_json=b'[{"a": 1}, {"owner": "bob"}]',
    )
    where, params = await threads_mod._search_where(request, grpc_context)  # noqa: SLF001
    # The alternatives are parenthesised, so they cannot widen past the owner.
    assert where == "((metadata @> %s)) AND ((metadata @> %s) OR (metadata @> %s))"
    assert [p.obj for p in params] == [{"owner": "alice"}, {"a": 1}, {"owner": "bob"}]


async def test_exclude_metadata_takes_one_object_or_a_list(grpc_context) -> None:
    for raw, count in ((b'{"a": 1}', 1), (b'[{"a": 1}, {"b": 2}]', 2)):
        request = pb.SearchThreadsRequest(exclude_metadata_json=raw)
        where, params = await threads_mod._search_where(request, grpc_context)  # noqa: SLF001
        assert where.count("NOT (metadata @> %s)") == count
        assert len(params) == count


class _FakeRedis:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def set(self, key: str, value: object, *, ex: int) -> None:
        self.calls.append(("set", key, ex))

    async def unlink(self, *keys: str) -> None:
        self.calls.append(("unlink", *keys))


async def test_dropping_a_live_threads_log_marks_its_runs_first(monkeypatch) -> None:
    # Marker first: a publish racing the delete is either removed with the log
    # or sees the marker, never left behind for a week.
    fake = _FakeRedis()
    monkeypatch.setattr(rds, "client", lambda: fake)

    await streamer.drop_thread_log(TID, ["r1", "r2"])

    assert [c[0] for c in fake.calls] == ["set", "set", "unlink"]
    assert fake.calls[0][1] == rds.keys.run_deleted("r1")
    assert rds.keys.thread_events(TID) in fake.calls[2]
    # The short replay cache stays for readers of the run's end.
    assert rds.keys.stream_cache(TID) not in fake.calls[2]
    assert config.STREAM_TTL_SECS <= 120
