"""The core's gRPC handlers against a real Postgres and Redis.

Covers what only shows up in SQL and Lua: event ordering, cancelled runs whose
worker is gone, deleting a thread mid-run, and which checkpoints a DeltaChannel
still needs. Rows use random ids and are removed afterwards; Redis keys live
under a throwaway prefix, so the running workers never see these runs.
"""

import os
import uuid
from pathlib import Path

import meteorjson
import pytest
from dotenv import dotenv_values

from server.core_server import checkpoint, config, control, db, rds, streamer
from server.core_server.servers.runs import RunsServer, settle_cancelled
from server.core_server.servers.threads import ThreadsServer
from server.grpc_common.proto import core_api_pb2 as pb
from tests.server.conftest import Abort

pytestmark = pytest.mark.integration

_REPO_ENV = Path(__file__).resolve().parents[3] / ".env"


def _setting(*names: str) -> str:
    env = dotenv_values(_REPO_ENV)
    return next((v for n in names if (v := os.getenv(n) or env.get(n))), "")


@pytest.fixture
async def core(monkeypatch):
    """Point the core at the local stack, isolated by a Redis key prefix."""
    postgres = _setting("CORE_SERVER_POSTGRES_URI", "POSTGRES_URI").replace("+psycopg", "")
    port = _setting("REDIS_LOCAL_PORT")
    if not postgres or not port:
        pytest.skip("POSTGRES_URI / REDIS_LOCAL_PORT not configured (env or repo .env)")
    prefix = f"test:{uuid.uuid4()}:"
    monkeypatch.setattr(config, "POSTGRES_URI", postgres)
    monkeypatch.setattr(config, "REDIS_URI", f"redis://localhost:{port}")
    monkeypatch.setattr(rds, "_PREFIX", prefix)
    await db.open_pool()
    yield
    redis = rds.client()
    async for key in redis.scan_iter(match=f"{prefix}*", count=1000):
        await redis.unlink(key)
    await rds.close()
    await db.close_pool()


class _Thread:
    """One thread with hand-made runs and checkpoints."""

    def __init__(self) -> None:
        self.id = str(uuid.uuid4())

    async def create(self, **columns: object) -> None:
        await db.execute(
            "INSERT INTO thread (thread_id, metadata, status, has_next, failed, error) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                self.id,
                '{"owner": "alice"}',
                columns.get("status", "busy"),
                columns.get("has_next"),
                columns.get("failed"),
                columns.get("error"),
            ),
        )

    async def run(self, *, cancel: str | None = None, alive: bool = True) -> str:
        run_id = str(uuid.uuid4())
        await db.execute(
            "INSERT INTO run (run_id, thread_id, assistant_id, status, kwargs, cancel_action) "
            "VALUES (%s, %s, %s, 'running', '{}', %s)",
            (run_id, self.id, str(uuid.uuid4()), cancel),
        )
        if alive:
            await db.execute(
                "INSERT INTO run_heartbeat (run_id, heartbeat_at) VALUES (%s, NOW())",
                (run_id,),
            )
        return run_id

    async def checkpoint(
        self,
        run_id: str,
        n: int,
        *,
        counters: dict | None = None,
        writes: str | None = None,
    ) -> str:
        """Add checkpoint number `n`, a child of number `n - 1`."""
        cid = self.cid(n)
        metadata: dict = {"source": "loop"}
        if counters is not None:
            metadata["counters_since_delta_snapshot"] = counters
        await db.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_id, run_id, parent_checkpoint_id, "
            "checkpoint, metadata) VALUES (%s, %s, %s, %s, '{\"channel_versions\": {}}', %s)",
            (self.id, cid, run_id, self.cid(n - 1) if n > 1 else None, _json(metadata)),
        )
        if writes:
            await db.execute(
                "INSERT INTO checkpoint_writes (thread_id, checkpoint_id, task_id, idx, channel, "
                "type, blob) VALUES (%s, %s, %s, 0, %s, 'msgpack', '')",
                (self.id, cid, str(uuid.uuid4()), writes),
            )
        return cid

    @staticmethod
    def cid(n: int) -> str:
        return f"00000000-0000-6000-8000-{n:012d}"

    async def checkpoints(self) -> dict[int, int | None]:
        """Number -> parent's number of the checkpoints left."""
        rows = await db.fetch(
            "SELECT checkpoint_id, parent_checkpoint_id FROM checkpoints WHERE thread_id = %s "
            "ORDER BY checkpoint_id",
            (self.id,),
        )

        def number(value: uuid.UUID) -> int:
            return int(str(value)[-12:])

        return {
            number(r["checkpoint_id"]): (parent := r["parent_checkpoint_id"]) and number(parent)
            for r in rows
        }

    async def row(self) -> dict:
        row = await db.fetchrow("SELECT * FROM thread WHERE thread_id = %s", (self.id,))
        assert row is not None, "the thread row is gone"
        return row

    async def statuses(self) -> list[tuple[str, str]]:
        """The `run_status` events published on the thread, in order."""
        events = await streamer.replay(self.id, None, None)
        found = [meteorjson.loads(m) for _, event, m, _ in events if event == "run_status"]
        return [(e["run_id"], e["status"]) for e in found]


def _json(value: object) -> str:
    return meteorjson.dumps(value).decode()


@pytest.fixture
async def thread(core):
    t = _Thread()
    yield t
    run_ids = await db.fetch("SELECT run_id FROM run WHERE thread_id = %s", (t.id,))
    await db.execute(
        "DELETE FROM run_heartbeat WHERE run_id = ANY(%s)",
        ([r["run_id"] for r in run_ids],),
    )
    for table in ("run", "checkpoint_writes", "checkpoint_blobs", "checkpoints", "thread"):
        await db.execute(f"DELETE FROM {table} WHERE thread_id = %s", (t.id,))  # noqa: S608
    await db.execute("DELETE FROM checkpoint_delete_queue WHERE thread_id = %s", (t.id,))


async def _run_or_none(run_id: str) -> dict | None:
    return await db.fetchrow("SELECT * FROM run WHERE run_id = %s", (run_id,))


async def _run_row(run_id: str) -> dict:
    row = await _run_or_none(run_id)
    assert row is not None, "the run row is gone"
    return row


def _settle(
    thread: _Thread,
    run_id: str,
    status: str,
    *,
    exception_json: bytes | None = None,
    refused_resume: bool = False,
) -> pb.SetThreadJointStatusRequest:
    return pb.SetThreadJointStatusRequest(
        thread_id=pb.UUID(value=thread.id),
        run_id=pb.UUID(value=run_id),
        run_status=status,
        graph_id="g",
        exception_json=exception_json,
        refused_resume=refused_resume,
    )


# --- run_status events --------------------------------------------------------------


async def test_finishing_a_run_counts_and_announces_the_change(thread, grpc_context) -> None:
    await thread.create()
    run_id = await thread.run()

    await ThreadsServer().SetJointStatus(_settle(thread, run_id, "success"), grpc_context)

    row = await _run_row(run_id)
    assert (row["status"], row["status_generation"]) == ("success", 1)
    assert await thread.statuses() == [(run_id, "success")]


async def test_a_late_status_event_is_dropped(thread) -> None:
    def event(status: str, seq: int):
        return streamer.publish(
            thread.id,
            None,
            "run_status",
            _json({"run_id": "r", "status": status}).encode(),
            publisher_id="run_status:r",
            seq=seq,
        )

    assert await event("success", 2)
    assert await event("running", 1) is None
    assert await thread.statuses() == [("r", "success")]


async def test_refused_resume_fails_the_run_but_keeps_the_thread_waiting(
    thread,
    grpc_context,
) -> None:
    await thread.create(has_next=True, failed=False)
    run_id = await thread.run()

    await ThreadsServer().SetJointStatus(
        _settle(thread, run_id, "error", exception_json=b'{"error": "x"}', refused_resume=True),
        grpc_context,
    )

    run, row = await _run_row(run_id), await thread.row()
    assert (run["status"], run["refused_resume"]) == ("error", True)
    assert (row["status"], row["error"]) == ("interrupted", None)


async def test_rolling_back_a_run_keeps_the_threads_earlier_error(thread, grpc_context) -> None:
    await thread.create(failed=True, error=b'{"error": "before"}')
    run_id = await thread.run(cancel="rollback")

    await ThreadsServer().SetJointStatus(_settle(thread, run_id, "rollback"), grpc_context)

    row = await thread.row()
    assert await _run_or_none(run_id) is None
    assert (row["status"], bytes(row["error"])) == ("error", b'{"error": "before"}')
    assert await thread.statuses() == [(run_id, "deleted")]


# --- cancelled runs whose worker is gone ---------------------------------------------


@pytest.mark.parametrize(("action", "left"), [("interrupt", "interrupted"), ("rollback", None)])
async def test_drained_run_with_a_pending_cancel_is_settled(
    thread,
    grpc_context,
    action,
    left,
) -> None:
    await thread.create()
    run_id = await thread.run(cancel=action)

    await RunsServer().Requeue(pb.RequeueRunRequest(run_id=pb.UUID(value=run_id)), grpc_context)

    row = await _run_or_none(run_id)
    assert (row and row["status"]) == left
    assert (await thread.row())["status"] == "idle"


async def test_a_cancelled_run_with_a_live_worker_is_left_to_it(thread) -> None:
    await thread.create()
    run_id = await thread.run(cancel="interrupt")
    assert await settle_cancelled(run_id, stale_secs=120) is False
    assert (await _run_row(run_id))["status"] == "running"


# --- deleting under a running worker ----------------------------------------------------


async def test_deleting_a_running_run_asks_its_worker_to_roll_back(thread, grpc_context) -> None:
    await thread.create()
    run_id = await thread.run()

    await RunsServer().Delete(
        pb.DeleteRunRequest(run_id=pb.UUID(value=run_id), thread_id=pb.UUID(value=thread.id)),
        grpc_context,
    )

    row = await _run_row(run_id)
    assert (row["status"], row["cancel_action"]) == ("running", "rollback")
    assert [s async for s in control.enter(thread.id, run_id)] == [("rollback", "run deleted")]


async def test_deleting_an_unowned_run_changes_nothing(thread, grpc_context) -> None:
    await thread.create()
    run_id = await thread.run()
    owner = pb.AuthFilter()
    owner.eq.CopyFrom(pb.EqAuthFilter(key="owner", match='"bob"'))

    with pytest.raises(Abort):
        await RunsServer().Delete(
            pb.DeleteRunRequest(
                run_id=pb.UUID(value=run_id),
                thread_id=pb.UUID(value=thread.id),
                filters=[owner],
            ),
            grpc_context,
        )

    assert (await _run_row(run_id))["cancel_action"] is None


async def test_deleting_a_thread_takes_its_background_subagents_along(
    thread,
    grpc_context,
) -> None:
    await thread.create()
    subagent, foreign = _Thread(), _Thread()
    for t, owner in ((subagent, "alice"), (foreign, "bob")):
        await t.create()
        # Anyone can write this metadata on a thread of their own.
        await db.execute(
            "UPDATE thread SET metadata = %s WHERE thread_id = %s",
            (_json({"owner": owner, "parent_thread_id": thread.id}), t.id),
        )
    run_id = await subagent.run()
    alice = pb.AuthFilter()
    alice.eq.CopyFrom(pb.EqAuthFilter(key="owner", match='"alice"'))
    try:
        await ThreadsServer().Delete(
            pb.DeleteThreadRequest(thread_id=pb.UUID(value=thread.id), filters=[alice]),
            grpc_context,
        )

        left = await db.fetch(
            "SELECT thread_id FROM thread WHERE thread_id = ANY(%s::uuid[])",
            ([thread.id, subagent.id, foreign.id],),
        )
        assert [str(r["thread_id"]) for r in left] == [foreign.id]
        # The subagent's worker is told to stop.
        assert [s async for s in control.enter(subagent.id, run_id)] == [
            ("rollback", "run deleted"),
        ]
    finally:
        await db.execute("DELETE FROM run_heartbeat WHERE run_id = %s", (run_id,))
        await db.execute("DELETE FROM run WHERE run_id = %s", (run_id,))
        ids = ([subagent.id, foreign.id],)
        await db.execute("DELETE FROM thread WHERE thread_id = ANY(%s::uuid[])", ids)
        await db.execute(
            "DELETE FROM checkpoint_delete_queue WHERE thread_id = ANY(%s::uuid[])",
            ids,
        )


async def test_deleting_a_thread_mid_run_leaves_no_long_lived_events(thread, grpc_context) -> None:
    await thread.create()
    run_id = await thread.run()
    redis, log = rds.client(), rds.keys.thread_events(thread.id)
    await streamer.publish(thread.id, run_id, "tools", b'{"private": 1}')
    assert await redis.exists(log)

    await ThreadsServer().Delete(
        pb.DeleteThreadRequest(thread_id=pb.UUID(value=thread.id)),
        grpc_context,
    )
    # The worker has not stopped yet and still publishes.
    await streamer.publish(thread.id, run_id, "tools", b'{"private": 2}')
    await control.mark_done(thread.id, run_id)

    assert not await redis.exists(log)
    # Readers can still follow the run to its end, for as long as the cache lives.
    cache = rds.keys.stream_cache(thread.id)
    assert 0 < await redis.ttl(cache) <= config.STREAM_TTL_SECS
    assert streamer.is_done(*(await streamer.replay(thread.id, run_id, None))[-1][1:3])


async def test_a_run_deleting_its_own_thread_is_not_told_to_stop(thread, grpc_context) -> None:
    await thread.create()
    own, other = await thread.run(), await thread.run()

    await ThreadsServer().Delete(
        pb.DeleteThreadRequest(
            thread_id=pb.UUID(value=thread.id),
            deleted_by_run_id=pb.UUID(value=own),
        ),
        grpc_context,
    )

    redis, key = rds.client(), rds.keys.channel_run_control
    assert await redis.get(key(thread.id, own)) is None
    assert await redis.get(key(thread.id, other)) == b"rollback"


# --- checkpoints a DeltaChannel still needs -----------------------------------------------


async def test_deleting_a_run_keeps_its_delta_checkpoints(thread) -> None:
    await thread.create()
    delta, plain = await thread.run(), await thread.run()
    await thread.checkpoint(delta, 1, counters={"messages": [1, 1]})
    await thread.checkpoint(plain, 2)

    await checkpoint.delete_for_runs([delta, plain])

    assert list(await thread.checkpoints()) == [1]


async def test_rolling_back_drops_delta_checkpoints_nobody_built_on(thread) -> None:
    await thread.create()
    first, second = await thread.run(), await thread.run()
    await thread.checkpoint(first, 1, counters={"messages": [1, 1]})
    await thread.checkpoint(second, 2, counters={"messages": [2, 2]})

    await checkpoint.delete_for_rolled_back_runs([first])
    assert list(await thread.checkpoints()) == [1, 2]
    await checkpoint.delete_for_rolled_back_runs([second])
    assert list(await thread.checkpoints()) == [1]


async def test_pruning_keeps_and_relinks_what_the_latest_state_is_rebuilt_from(thread) -> None:
    await thread.create()
    run_id = await thread.run()
    # 1 and 3 hold writes to the delta channel; 2 does not.
    await thread.checkpoint(run_id, 1, counters={"messages": [1, 1]}, writes="messages")
    await thread.checkpoint(run_id, 2, counters={"messages": [1, 2]}, writes="other")
    await thread.checkpoint(run_id, 3, counters={"messages": [2, 3]}, writes="messages")
    await thread.checkpoint(run_id, 4, counters={"messages": [2, 4]})

    await checkpoint.prune_keep_latest([thread.id])

    assert await thread.checkpoints() == {1: None, 3: 1, 4: 3}


async def test_pruning_without_delta_channels_keeps_only_the_latest(thread) -> None:
    await thread.create()
    run_id = await thread.run()
    for n in (1, 2, 3):
        await thread.checkpoint(run_id, n)

    await checkpoint.prune_keep_latest([thread.id])

    assert list(await thread.checkpoints()) == [3]
