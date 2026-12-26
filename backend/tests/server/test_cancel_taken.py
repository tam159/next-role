"""`reason=taken` cancels: only a run that hasn't started can be absorbed.

The active run takes a queued run's input and cancels it with this reason. If
the queued run started in the meantime, cancelling it would kill the user's
message mid-answer, so the core must refuse and leave it running.
"""

import uuid

import grpc
import pytest

from server.core_server.servers import runs as runs_mod
from server.grpc_common.proto import core_api_pb2 as pb
from tests.server.conftest import Abort

TID = str(uuid.uuid4())
RID = str(uuid.uuid4())
TAKEN = "taken: input absorbed for steering"


def _request(reason: str) -> pb.CancelRunRequest:
    return pb.CancelRunRequest(
        run_ids=pb.CancelRunIdsTarget(
            thread_id=pb.UUID(value=TID),
            run_ids=[pb.UUID(value=RID)],
        ),
        reason=reason,
    )


@pytest.fixture
def cancelled(monkeypatch):
    """Script the run's status; collect what reaches `cancel_runs`."""
    seen: list[list[str]] = []

    def script(status: str, *, still_pending: bool = True) -> list[list[str]]:
        async def fetch(*_: object, **__: object) -> list[dict]:
            return [{"run_id": RID, "thread_id": TID, "status": status}]

        async def cancel_runs(rows: list[dict], _action: str, _reason: str) -> list:
            seen.append([r["status"] for r in rows])
            return [r["run_id"] for r in rows] if still_pending else []

        monkeypatch.setattr(runs_mod.db, "fetch", fetch)
        monkeypatch.setattr(runs_mod, "cancel_runs", cancel_runs)
        return seen

    return script


async def test_a_pending_run_can_be_taken(cancelled, grpc_context) -> None:
    seen = cancelled("pending")
    await runs_mod.RunsServer().Cancel(_request(TAKEN), grpc_context)
    assert seen == [["pending"]]


async def test_a_running_run_is_neither_taken_nor_cancelled(cancelled, grpc_context) -> None:
    seen = cancelled("running")
    with pytest.raises(Abort) as exc:
        await runs_mod.RunsServer().Cancel(_request(TAKEN), grpc_context)
    assert exc.value.code == grpc.StatusCode.NOT_FOUND
    assert seen == [[]]


async def test_a_run_that_starts_during_the_cancel_is_not_taken(cancelled, grpc_context) -> None:
    cancelled("pending", still_pending=False)
    with pytest.raises(Abort) as exc:
        await runs_mod.RunsServer().Cancel(_request(TAKEN), grpc_context)
    assert exc.value.code == grpc.StatusCode.NOT_FOUND


async def test_an_ordinary_cancel_still_stops_a_running_run(cancelled, grpc_context) -> None:
    seen = cancelled("running")
    await runs_mod.RunsServer().Cancel(_request("interrupt requested"), grpc_context)
    assert seen == [["running"]]
