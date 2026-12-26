"""Background jobs (Go: internal/background + checkpoint/deferreddelete).

Each job takes a Redis lock so only one replica does the work per interval.
"""

from __future__ import annotations

import asyncio
import logging

from server.core_server import checkpoint, config, control, db, queue, rds, runstatus

logger = logging.getLogger(__name__)


async def sweep_runs() -> list:
    """Safety net for the queue (Go: runsRepoImpl.Sweep).

    1. re-file tickets for pending runs whose ticket was lost (Redis flush, crash
       between INSERT and enqueue, delayed runs that became due);
    2. hand runs whose worker stopped heartbeating back to the queue, or, when their
       cancellation was already requested, settle them as cancelled.
    """
    from server.core_server.servers.runs import settle_cancelled

    await queue.refile_delayed_without_level()
    pending = await db.fetch(
        "SELECT run_id, thread_id, created_at, priority FROM run WHERE status = 'pending' "
        "AND NOT EXISTS (SELECT 1 FROM run r2 WHERE r2.thread_id = run.thread_id AND r2.status = 'running') "
        "AND created_at <= NOW()",
    )
    await queue.enqueue_rows(pending)

    swept = []
    for r in await db.fetch("SELECT run_id FROM run WHERE status = 'running'"):
        if await control.is_alive(r["run_id"]):
            continue
        row = await db.fetchrow(
            f"UPDATE run SET status = 'pending', updated_at = NOW(), {runstatus.BUMP}, attempts = GREATEST(attempts, 1) "
            "WHERE run_id = %s AND status = 'running' AND cancel_action IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM run_heartbeat h WHERE h.run_id = run.run_id "
            "AND h.heartbeat_at > NOW() - make_interval(secs => %s)) "
            f"RETURNING {runstatus.CHANGED}, created_at, priority",
            (r["run_id"], config.HEARTBEAT_TTL_SECS),
        )
        if row:
            logger.warning("Sweep: re-queued abandoned run run_id=%s", row["run_id"])
            await runstatus.publish([row])
            await queue.enqueue_rows([row])
            swept.append(row["run_id"])
        elif await settle_cancelled(r["run_id"], stale_secs=config.HEARTBEAT_TTL_SECS):
            logger.warning("Sweep: settled abandoned cancelled run run_id=%s", r["run_id"])
            swept.append(r["run_id"])
    await db.execute(
        "DELETE FROM run_heartbeat WHERE heartbeat_at <= NOW() - make_interval(secs => %s)",
        (config.HEARTBEAT_TTL_SECS,),
    )
    return swept


async def sweep_thread_ttl() -> int:
    from server.core_server.servers.threads import delete_threads

    rows = await db.fetch(
        "SELECT thread_id, strategy FROM thread_ttl WHERE expires_at < (CURRENT_TIMESTAMP AT TIME ZONE 'UTC') LIMIT 10000",
    )
    expired = [r["thread_id"] for r in rows if r["strategy"] == "delete"]
    keep_latest = [r["thread_id"] for r in rows if r["strategy"] == "keep_latest"]
    # never delete a thread that is mid-run
    if expired:
        busy = await db.fetch(
            "SELECT DISTINCT thread_id FROM run WHERE thread_id = ANY(%s::uuid[]) AND status IN ('pending','running')",
            (expired,),
        )
        busy_ids = {b["thread_id"] for b in busy}
        await delete_threads([t for t in expired if t not in busy_ids])
    if keep_latest:
        await checkpoint.prune_keep_latest(keep_latest)
        await db.execute(
            "UPDATE thread_ttl SET created_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC' "
            "WHERE thread_id = ANY(%s::uuid[]) AND strategy = 'keep_latest'",
            (keep_latest,),
        )
    return len(rows)


async def sweep_store_ttl() -> int:
    return await db.execute("DELETE FROM store WHERE expires_at IS NOT NULL AND expires_at < NOW()")


async def drain_checkpoint_delete_queue() -> int:
    rows = await db.fetch(
        "DELETE FROM checkpoint_delete_queue WHERE id IN (SELECT id FROM checkpoint_delete_queue ORDER BY id "
        "FOR UPDATE SKIP LOCKED LIMIT %s) RETURNING thread_id, checkpoint_ns, checkpoint_id",
        (config.CHECKPOINT_DELETE_BATCH,),
    )
    await checkpoint.delete_checkpoints(
        [(r["thread_id"], r["checkpoint_ns"], r["checkpoint_id"]) for r in rows],
    )
    return len(rows)


async def _loop(
    name: str,
    interval: float,
    lock_key: str,
    lock_ttl: int,
    job,
    marker: tuple[str, int] | None = None,
):
    while True:
        try:
            if marker is None or not await rds.recently_done(marker[0]):
                async with rds.lock(rds.keys.lock(lock_key), ttl=lock_ttl) as owned:
                    if owned:
                        n = await job()
                        if marker:
                            await rds.mark_done(*marker)
                        if n:
                            logger.info(
                                "%s: done result=%s",
                                name,
                                n if isinstance(n, int) else len(n),
                            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s failed", name)
        await asyncio.sleep(interval)


def start() -> list[asyncio.Task]:
    jobs = [
        (
            "runs-sweeper",
            config.RUNS_SWEEP_INTERVAL_SECS,
            "run:sweep:v2",
            300,
            sweep_runs,
            ("run:last_sweep", 60),
        ),
        (
            "thread-ttl-sweeper",
            config.THREAD_TTL_SWEEP_INTERVAL_SECS,
            "thread:sweep",
            300,
            sweep_thread_ttl,
            ("thread:last_sweep", 150),
        ),
        (
            "store-ttl-sweeper",
            config.STORE_TTL_SWEEP_INTERVAL_SECS,
            "store:sweep",
            300,
            sweep_store_ttl,
            ("store:last_sweep", 150),
        ),
        (
            "checkpoint-delete-worker",
            config.CHECKPOINT_DELETE_POLL_SECS,
            "checkpoint-delete",
            30,
            drain_checkpoint_delete_queue,
            None,
        ),
    ]
    return [asyncio.create_task(_loop(*j), name=j[0]) for j in jobs]
