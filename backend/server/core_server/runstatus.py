"""`run_status` events (Go: internal/runstatus, new in 0.20).

Every change of a run's status is announced on its thread's stream as a
thread-wide event `run_status {"run_id", "status"}`, so a client following the
thread sees runs join and leave the queue without polling.  A run whose row is
removed is announced as `deleted`.

`run.status_generation` keeps the events in order.  Each status change adds one
in the same UPDATE, so the number follows commit order, and it doubles as the
publisher's `seq`: if two processes publish out of order, the stream drops the
older event instead of showing the run going backwards.

Hence the rule for every statement that writes `run.status`: use `BUMP`, return
`CHANGED`, and pass the rows to `publish` (or `publish_deleted`) after commit.
"""

from __future__ import annotations

import logging

from server.core_server import streamer
from server.core_server.convert import dumps

logger = logging.getLogger(__name__)

BUMP = "status_generation = status_generation + 1"
CHANGED = "run_id, thread_id, status, status_generation"


async def _publish(row: dict, status: str, generation: int) -> None:
    run_id = str(row["run_id"])
    try:
        await streamer.publish(
            str(row["thread_id"]),
            None,
            "run_status",
            dumps({"run_id": run_id, "status": status}),
            publisher_id=f"run_status:{run_id}",
            seq=generation,
        )
    except Exception:
        # The status itself is committed; clients see it on their next read of the thread's runs.
        logger.exception("failed to publish a run_status event run_id=%s", run_id)


async def publish(rows: list[dict]) -> None:
    for r in rows:
        await _publish(r, r["status"], r["status_generation"])


async def publish_deleted(rows: list[dict]) -> None:
    """rows come from DELETE ... RETURNING, so they still carry the last generation."""
    for r in rows:
        await _publish(r, "deleted", r["status_generation"] + 1)
