"""Ownership gates in the core's thread and run RPCs.

The API sends the caller's auth filters on every request and, on several
paths, relies on the core to enforce them. A row the caller does not own must
look like a row that does not exist — and nothing may be subscribed, read or
adopted before that check.
"""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import grpc
import pytest
from psycopg.types.json import Jsonb

from server.core_server.servers import runs as runs_mod
from server.core_server.servers import threads as threads_mod
from server.grpc_common.proto import core_api_pb2 as pb
from tests.server.conftest import Abort

TID = str(uuid.uuid4())
RID = str(uuid.uuid4())
AID = str(uuid.uuid4())


def _owner_filter(owner: str = "alice") -> pb.AuthFilter:
    f = pb.AuthFilter()
    f.eq.CopyFrom(pb.EqAuthFilter(key="owner", match=f'"{owner}"'))
    return f


class _Queries:
    """Records queries and answers `fetchrow` from a scripted list."""

    def __init__(self, *answers: dict | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, list]] = []

    async def fetchrow(
        self,
        sql: str,
        params: list | tuple | None = None,
        *,
        c: object = None,
    ) -> dict | None:
        self.calls.append((sql, list(params or [])))
        return self.answers.pop(0) if self.answers else None


@asynccontextmanager
async def _fake_tx():
    yield object()


class _NeverSubscribe:
    def __init__(self, *_: object) -> None:
        pass

    async def open(self) -> None:
        pytest.fail("subscribed before the ownership check")

    async def close(self) -> None:
        return None


class _OneEvent:
    """A subscription that delivers a single live event."""

    def __init__(self, *_: object) -> None:
        pass

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def events(self, idle_timeout: float = 5.0):
        yield ("1-0", "values", b"{}", RID)


def _bound_owner(params: list) -> list:
    return [p.obj for p in params if isinstance(p, Jsonb)]


async def test_thread_stream_unowned_aborts_before_subscribe(monkeypatch, grpc_context) -> None:
    queries = _Queries(None)
    monkeypatch.setattr(threads_mod.db, "fetchrow", queries.fetchrow)
    monkeypatch.setattr(threads_mod.streamer, "Subscription", _NeverSubscribe)
    request = pb.StreamThreadRequest(thread_id=pb.UUID(value=TID), filters=[_owner_filter()])

    with pytest.raises(Abort) as exc:
        await anext(threads_mod.ThreadsServer().Stream(request, grpc_context))

    assert exc.value.code == grpc.StatusCode.NOT_FOUND
    sql, params = queries.calls[0]
    assert "metadata @> %s" in sql
    assert _bound_owner(params) == [{"owner": "alice"}]


async def test_thread_stream_without_filters_skips_the_lookup(monkeypatch, grpc_context) -> None:
    async def no_query(*_: object, **__: object) -> None:
        pytest.fail("no ownership query is expected without auth filters")

    monkeypatch.setattr(threads_mod.db, "fetchrow", no_query)
    monkeypatch.setattr(threads_mod.streamer, "Subscription", _OneEvent)
    request = pb.StreamThreadRequest(thread_id=pb.UUID(value=TID))

    events = [ev async for ev in threads_mod.ThreadsServer().Stream(request, grpc_context)]

    assert [(ev.event_type, ev.stream_id, ev.run_id) for ev in events] == [("values", "1-0", RID)]


async def test_thread_storage_unowned_is_not_found(monkeypatch, grpc_context) -> None:
    queries = _Queries(None)
    monkeypatch.setattr(threads_mod.db, "fetchrow", queries.fetchrow)
    request = pb.GetThreadStorageRequest(thread_id=pb.UUID(value=TID), filters=[_owner_filter()])

    with pytest.raises(Abort) as exc:
        await threads_mod.ThreadsServer().Storage(request, grpc_context)

    assert exc.value.code == grpc.StatusCode.NOT_FOUND
    assert _bound_owner(queries.calls[0][1]) == [{"owner": "alice"}]
    assert len(queries.calls) == 1  # no storage totals were read


def _thread_row(*, owned: bool) -> dict:
    now = datetime.now(UTC)
    return {
        "thread_id": uuid.UUID(TID),
        "created_at": now,
        "updated_at": now,
        "state_updated_at": now,
        "status": "idle",
        "priority": None,
        "fairness_group": None,
        "metadata": {"owner": "bob"},
        "config": {},
        "values": {"secret": "bob's data"},
        "interrupts": {},
        "error": None,
        "owned": owned,
    }


async def test_thread_create_do_nothing_on_unowned_reports_conflict(
    monkeypatch,
    grpc_context,
) -> None:
    queries = _Queries(_thread_row(owned=False))
    monkeypatch.setattr(threads_mod.db, "fetchrow", queries.fetchrow)
    monkeypatch.setattr(threads_mod.db, "tx", _fake_tx)
    request = pb.CreateThreadRequest(
        thread_id=pb.UUID(value=TID),
        filters=[_owner_filter()],
        if_exists=pb.OnConflictBehavior.DO_NOTHING,
    )

    with pytest.raises(Abort) as exc:
        await threads_mod.ThreadsServer().Create(request, grpc_context)

    assert exc.value.code == grpc.StatusCode.ALREADY_EXISTS
    assert _bound_owner(queries.calls[0][1]) == [{"owner": "alice"}]


async def test_thread_create_do_nothing_on_owned_returns_the_thread(
    monkeypatch,
    grpc_context,
) -> None:
    monkeypatch.setattr(threads_mod.db, "fetchrow", _Queries(_thread_row(owned=True)).fetchrow)
    monkeypatch.setattr(threads_mod.db, "tx", _fake_tx)
    request = pb.CreateThreadRequest(
        thread_id=pb.UUID(value=TID),
        filters=[_owner_filter("bob")],
        if_exists=pb.OnConflictBehavior.DO_NOTHING,
    )

    thread = await threads_mod.ThreadsServer().Create(request, grpc_context)

    assert thread.thread_id.value == TID


async def _join_requests(*, ignore_run_not_found: bool = False):
    yield pb.StreamRunClientMessage(
        subscribe=pb.SubscribeRunRequest(thread_id=pb.UUID(value=TID), run_id=pb.UUID(value=RID)),
    )
    yield pb.StreamRunClientMessage(
        join=pb.JoinRunRequest(
            filters=[_owner_filter()],
            ignore_run_not_found=ignore_run_not_found,
        ),
    )


async def test_run_stream_join_on_unowned_thread_delivers_nothing(
    monkeypatch,
    grpc_context,
) -> None:
    queries = _Queries(None)
    monkeypatch.setattr(runs_mod.db, "fetchrow", queries.fetchrow)
    monkeypatch.setattr(runs_mod.streamer, "Subscription", _OneEvent)

    events = [ev async for ev in runs_mod.RunsServer().Stream(_join_requests(), grpc_context)]

    # The subscribe ack, then an in-band 404 — never the run's events.
    assert [ev.event_type for ev in events] == ["control", "error"]
    assert b'"status_code":404' in events[1].message
    assert _bound_owner(queries.calls[0][1]) == [{"owner": "alice"}]
    assert len(queries.calls) == 1  # the run row was never read


async def test_run_stream_join_on_unowned_thread_can_end_silently(
    monkeypatch,
    grpc_context,
) -> None:
    monkeypatch.setattr(runs_mod.db, "fetchrow", _Queries(None).fetchrow)
    monkeypatch.setattr(runs_mod.streamer, "Subscription", _OneEvent)

    requests = _join_requests(ignore_run_not_found=True)
    events = [ev async for ev in runs_mod.RunsServer().Stream(requests, grpc_context)]

    assert [ev.event_type for ev in events] == ["control"]


async def test_run_create_on_unowned_thread_is_not_found(monkeypatch, grpc_context) -> None:
    assistant = {
        "assistant_id": uuid.UUID(AID),
        "graph_id": "career_agent",
        "config": {},
        "metadata": {},
    }
    # assistant lookup, filtered thread lookup (not ours), insert hits the existing row
    queries = _Queries(assistant, None, None)
    monkeypatch.setattr(runs_mod.db, "fetchrow", queries.fetchrow)
    monkeypatch.setattr(runs_mod.db, "tx", _fake_tx)
    request = pb.CreateRunRequest(
        assistant_id=pb.UUID(value=AID),
        thread_id=pb.UUID(value=TID),
        kwargs_json=b"{}",
        thread_filters=[_owner_filter()],
        if_not_exists=pb.CreateRunBehavior.CREATE_THREAD_IF_THREAD_NOT_EXISTS,
    )

    with pytest.raises(Abort) as exc:
        await runs_mod.RunsServer().Create(request, grpc_context)

    assert exc.value.code == grpc.StatusCode.NOT_FOUND
    assert not any("INSERT INTO run" in sql for sql, _ in queries.calls)
