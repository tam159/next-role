"""Runs service (Go: runsServerImpl + runsRepoImpl).

Life of a run (each status change is also announced as a `run_status` event, see runstatus.py):

  Create      insert `run` (pending), mark the thread busy, file the thread's queue ticket
  Next        a worker pops due tickets and claims one pending run per thread (-> running)
  Enter       the worker holds a control stream open: heartbeat + cancel signals
  Publish     the worker emits stream events (stored in a Redis stream + pushed live)
  Stream      API handlers follow a run's events (subscribe first, then join/replay)
  Threads.SetJointStatus + MarkDone   settle run + thread, tell readers it's over
"""

from __future__ import annotations

import logging

import grpc
from google.protobuf.empty_pb2 import Empty

from server.core_server import checkpoint, control, db, queue, rds, runstatus, streamer
from server.core_server.convert import (
    MULTITASK_NAME,
    RUN_STATUS_NAME,
    STREAM_MODE_NAME,
    auth_filter_sql,
    dumps,
    from_ts,
    invalid,
    jsonb,
    loads,
    new_uuid,
    not_found,
    opt,
    run_to_proto,
    uid,
)
from server.core_server.servers.threads import status_expr, upsert_ttl
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto import enum_cancel_run_action_pb2 as eca
from server.grpc_common.proto import enum_control_signal_pb2 as ecs
from server.grpc_common.proto.core_api_pb2_grpc import RunsServicer

logger = logging.getLogger(__name__)

COLS = (
    "run.run_id, run.thread_id, run.assistant_id, run.created_at, run.updated_at, run.status, run.multitask_strategy, "
    "run.langsmith_session_name, run.cancel_reason, run.priority, run.refused_resume, run.metadata, run.kwargs"
)
# Per-run keys of `configurable` that the thread's remembered config leaves out.
RUN_IDENTITY = ("thread_id", "graph_id", "assistant_id", "run_id", "user_id")
FINAL = ("success", "error", "timeout", "interrupted", "rollback")


def _merge_config(assistant: dict, thread: dict, request: dict) -> dict:
    """assistant < thread < request, with `configurable` merged key by key (Go: mergeRunKwargs)."""
    cfg = {**assistant, **thread, **request}
    cfg["configurable"] = {
        **(assistant.get("configurable") or {}),
        **(thread.get("configurable") or {}),
        **(request.get("configurable") or {}),
    }
    return cfg


def _select_fields(paths) -> set[str] | None:
    names = {p.replace("_", "").lower() for p in paths}
    return {f for f in ("metadata", "kwargs") if f in names}


async def cancel_runs(rows: list[dict], action: str, reason: str) -> list:
    """Cancel in-flight runs (Go: runsRepoImpl.Cancel).

    running  -> record the intent on the row and signal the worker over the
                control channel; the worker stops and reports the final status.
    pending  -> no worker involved: `interrupt` marks them interrupted
                (stateless ones are deleted), `rollback` deletes them.  No `done`
                marker is stored: a reader waiting on such a run notices on its
                next status check.
    """
    running = [r for r in rows if r["status"] == "running"]
    pending = [r for r in rows if r["status"] == "pending"]
    signalled: list[dict] = []
    deleted: list[dict] = []
    interrupted: list[dict] = []
    next_runs: list[dict] = []
    async with db.tx() as c:
        if running:
            ids = [r["run_id"] for r in running]
            if action == "rollback":
                signalled = await db.fetch(
                    "UPDATE run SET cancel_action = 'rollback', cancel_reason = %s, updated_at = NOW() "
                    "WHERE run_id = ANY(%s::uuid[]) AND status = 'running' RETURNING run_id, thread_id",
                    (reason, ids),
                    c=c,
                )
            else:
                signalled = await db.fetch(
                    "UPDATE run SET cancel_action = 'interrupt', "
                    "cancel_reason = CASE WHEN cancel_action IS NULL THEN %s ELSE cancel_reason END, updated_at = NOW() "
                    "WHERE run_id = ANY(%s::uuid[]) AND status = 'running' AND (cancel_action IS NULL OR cancel_action = 'interrupt') "
                    "RETURNING run_id, thread_id",
                    (reason, ids),
                    c=c,
                )
        if pending:
            ids = [r["run_id"] for r in pending]
            threads = list({r["thread_id"] for r in pending})
            if action == "rollback":
                await checkpoint.delete_for_rolled_back_runs(ids, c=c)
                deleted = await db.fetch(
                    "DELETE FROM run WHERE run_id = ANY(%s::uuid[]) AND status = 'pending' "
                    f"RETURNING {runstatus.CHANGED}",
                    (ids,),
                    c=c,
                )
            else:
                deleted = await db.fetch(
                    "DELETE FROM run WHERE run_id = ANY(%s::uuid[]) AND status = 'pending' AND (kwargs->>'temporary')::boolean = true "
                    f"RETURNING {runstatus.CHANGED}",
                    (ids,),
                    c=c,
                )
                interrupted = await db.fetch(
                    f"UPDATE run SET status = 'interrupted', cancel_reason = %s, updated_at = NOW(), {runstatus.BUMP} "
                    "WHERE run_id = ANY(%s::uuid[]) "
                    "AND status = 'pending' AND (kwargs->>'temporary')::boolean IS DISTINCT FROM true "
                    f"RETURNING {runstatus.CHANGED}",
                    (reason, ids),
                    c=c,
                )
            await db.execute(
                f"UPDATE thread SET status = {status_expr()}, updated_at = NOW() WHERE thread_id = ANY(%s::uuid[])",
                (threads,),
                c=c,
            )
            # The cancelled run may have been the one holding the thread's ticket.
            next_runs = await db.fetch(
                "SELECT run_id, thread_id, created_at, priority FROM run WHERE status = 'pending' AND thread_id = ANY(%s::uuid[]) "
                "AND created_at = (SELECT MIN(r3.created_at) FROM run r3 WHERE r3.thread_id = run.thread_id AND r3.status = 'pending') "
                "AND NOT EXISTS (SELECT 1 FROM run r2 WHERE r2.thread_id = run.thread_id AND r2.status = 'running') "
                "ORDER BY created_at",
                (threads,),
                c=c,
            )
    await runstatus.publish_deleted(deleted)
    await runstatus.publish(interrupted)
    cancelled = [*signalled, *deleted, *interrupted]
    for r in cancelled:
        await control.signal(str(r["thread_id"]), str(r["run_id"]), action, reason)
    await queue.enqueue_rows(next_runs)
    return [r["run_id"] for r in cancelled]


async def settle_cancelled(run_id, *, stale_secs: int | None = None) -> bool:
    """Finish a running run whose cancellation was requested but whose worker is gone,
    drained or dead (Go: rollBackRunningRun and the interrupt twin next to it).

    Returns False when the run is not in that state.  `stale_secs` also requires that
    it has no heartbeat younger than that.
    """
    next_run = None
    async with db.tx() as c:
        run = await db.fetchrow(
            "SELECT thread_id, cancel_action FROM run WHERE run_id = %s AND status = 'running' AND cancel_action IS NOT NULL "
            "AND (%s::int IS NULL OR NOT EXISTS (SELECT 1 FROM run_heartbeat h WHERE h.run_id = run.run_id "
            "AND h.heartbeat_at > NOW() - make_interval(secs => %s))) FOR UPDATE",
            (run_id, stale_secs, stale_secs),
            c=c,
        )
        if run is None:
            return False
        rollback = run["cancel_action"] == "rollback"
        if rollback:
            await checkpoint.delete_for_rolled_back_runs([run_id], c=c)
            row = await db.fetchrow(
                f"DELETE FROM run WHERE run_id = %s RETURNING {runstatus.CHANGED}",
                (run_id,),
                c=c,
            )
        else:
            row = await db.fetchrow(
                f"UPDATE run SET status = 'interrupted', updated_at = NOW(), {runstatus.BUMP} WHERE run_id = %s "
                f"RETURNING {runstatus.CHANGED}",
                (run_id,),
                c=c,
            )
        thread = await db.fetchrow(
            f"UPDATE thread SET updated_at = NOW(), status = {status_expr()} WHERE thread_id = %s RETURNING status",
            (run["thread_id"],),
            c=c,
        )
        if thread is not None and thread["status"] == "busy":
            next_run = await db.fetchrow(
                "SELECT run_id, thread_id, created_at, priority FROM run WHERE status = 'pending' AND thread_id = %s "
                "ORDER BY created_at ASC LIMIT 1",
                (run["thread_id"],),
                c=c,
            )
    await (runstatus.publish_deleted if rollback else runstatus.publish)([row])
    if next_run is not None:
        await queue.enqueue_rows([next_run])
    return True


class RunsServer(RunsServicer):
    # -- CRUD ------------------------------------------------------------------
    async def Create(self, request, context):
        kwargs = loads(request.kwargs_json)
        req_config = kwargs.get("config") or {}
        metadata = loads(request.metadata_json) if opt(request, "metadata_json") else {}
        aid = request.assistant_id.value
        rid = uid(request, "run_id") or new_uuid()
        tid = uid(request, "thread_id")
        status = (
            RUN_STATUS_NAME.get(request.status, "pending")
            if opt(request, "status") is not None
            else "pending"
        )
        strategy = (
            MULTITASK_NAME.get(request.multitask_strategy, "reject")
            if opt(request, "multitask_strategy") is not None
            else "reject"
        )
        create_thread = (
            opt(request, "if_not_exists") == pb.CreateRunBehavior.CREATE_THREAD_IF_THREAD_NOT_EXISTS
        )
        prevent = bool(opt(request, "prevent_insert_if_inflight"))
        after_seconds = float(opt(request, "after_seconds") or 0)
        prio = opt(request, "priority_settings")

        inflight: list[dict] = []
        run: dict | None = None
        async with db.tx() as c:
            af, ap = auth_filter_sql(request.assistant_filters)
            assistant = await db.fetchrow(
                f"SELECT assistant_id, graph_id, config, metadata FROM assistant WHERE assistant_id = %s AND {af}",
                [aid, *ap],
                c=c,
            )
            if assistant is None:
                await not_found(context, "assistant", aid)
            thread = None
            if tid:
                tf, tp = auth_filter_sql(request.thread_filters)
                thread = await db.fetchrow(
                    f"SELECT thread_id, metadata, config, status, priority FROM thread WHERE thread_id = %s AND {tf} FOR UPDATE",
                    [tid, *tp],
                    c=c,
                )
                if thread is None and not create_thread:
                    await not_found(context, "thread", tid)
            is_new = thread is None
            base_meta = {
                "graph_id": assistant["graph_id"],
                "assistant_id": str(assistant["assistant_id"]),
            }
            if is_new:
                tid = tid or new_uuid()
                thread = await db.fetchrow(
                    "INSERT INTO thread (thread_id,metadata,config,status,state_updated_at) VALUES (%s,%s,%s,'busy',NOW()) "
                    "ON CONFLICT (thread_id) DO NOTHING RETURNING thread_id, metadata, config, status, priority",
                    (
                        tid,
                        jsonb(
                            {
                                **base_meta,
                                **{k: v for k, v in metadata.items() if k != "assistant_id"},
                            },
                        ),
                        jsonb({"configurable": req_config.get("configurable") or {}}),
                    ),
                    c=c,
                )
                if thread is None:
                    # The id exists but the filtered select above did not return it:
                    # someone else's thread.  Unowned rows stay NOT_FOUND.
                    await not_found(context, "thread", tid)
                thread_meta: dict = {}
                if ttl := ttl_config_from(request):
                    await upsert_ttl(c, tid, *ttl)
            else:
                thread_meta = thread["metadata"] or {}
                if strategy != "enqueue" or prevent:
                    inflight = await db.fetch(
                        f"SELECT {COLS} FROM run WHERE thread_id = %s AND (run.status = 'pending' OR run.status = 'running')",
                        (tid,),
                        c=c,
                    )

            if not (prevent and inflight):
                cfg = _merge_config(
                    assistant["config"] or {},
                    (thread["config"] or {}) if not is_new else {},
                    req_config,
                )
                configurable = cfg["configurable"]
                configurable.update(
                    run_id=rid,
                    thread_id=str(tid),
                    graph_id=assistant["graph_id"],
                    assistant_id=str(assistant["assistant_id"]),
                )
                if not configurable.get("user_id") and request.HasField("user_id"):
                    configurable["user_id"] = request.user_id
                cfg["metadata"] = {
                    **(assistant["metadata"] or {}),
                    **thread_meta,
                    **{"assistant_id": aid},
                    **metadata,
                }
                run_meta = {"assistant_id": aid, **metadata}
                if not is_new:
                    # Thread remembers the last run's effective config (minus per-run identity keys).
                    tcfg = {k: v for k, v in cfg.items() if k != "metadata"}
                    tcfg["configurable"] = {
                        k: v for k, v in configurable.items() if k not in RUN_IDENTITY
                    }
                    if not tcfg["configurable"]:
                        del tcfg["configurable"]
                    await db.execute(
                        "UPDATE thread SET metadata = metadata || %s, config = %s, status = 'busy', updated_at = NOW() "
                        "WHERE thread_id = %s",
                        (jsonb(base_meta), jsonb(tcfg), tid),
                        c=c,
                    )
                priority = prio.priority if prio is not None else (thread.get("priority") or 0)
                if prio is not None:
                    await db.execute(
                        "UPDATE thread SET priority = %s, fairness_group = %s WHERE thread_id = %s",
                        (prio.priority, opt(prio, "fairness_group"), tid),
                        c=c,
                    )
                run = await db.fetchrow(
                    "INSERT INTO run (run_id,thread_id,assistant_id,metadata,status,kwargs,multitask_strategy,"
                    "langsmith_session_name,priority,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW() + make_interval(secs => %s)) "
                    f"RETURNING {COLS}",
                    (
                        rid,
                        tid,
                        aid,
                        jsonb(run_meta),
                        status,
                        jsonb({**kwargs, "config": cfg}),
                        strategy,
                        opt(request, "langsmith_session_name"),
                        priority,
                        after_seconds,
                    ),
                    c=c,
                )
        if run is not None:
            # Before the ticket is filed, so no worker can announce `running` first.
            await runstatus.publish([{**run, "status_generation": 0}])
            if run["status"] == "pending":
                await queue.enqueue_rows([run])
        runs = ([run] if run is not None else []) + inflight
        return pb.CreateRunResponse(runs=[run_to_proto(r) for r in runs])

    async def Get(self, request, context):
        f, p = auth_filter_sql(request.filters, "thread.metadata")
        row = await db.fetchrow(
            f"SELECT {COLS} FROM run JOIN thread USING (thread_id) WHERE run_id = %s AND thread_id = %s AND {f}",
            [request.run_id.value, request.thread_id.value, *p],
        )
        if row is None:
            await not_found(context, "run", request.run_id.value)
        mask = opt(request, "read_mask")
        return run_to_proto(row, _select_fields(mask.paths) if mask is not None else None)

    async def Search(self, request, context):
        f, p = auth_filter_sql(request.filters, "thread.metadata")
        where, params = ["run.thread_id = %s", f], [request.thread_id.value, *p]
        if opt(request, "status") is not None:
            where.append("run.status = %s")
            params.append(RUN_STATUS_NAME.get(request.status, "pending"))
        if (cursor := opt(request, "before")) is not None:
            created_at, run_id = from_ts(cursor, "created_at"), uid(cursor, "run_id")
            if opt(request, "offset"):
                await invalid(context, "before cannot be combined with offset")
            if created_at is None:
                await invalid(context, "invalid before: created_at is required")
            if run_id is None:
                await invalid(context, "invalid before.run_id; from: UUID is required")
            where.append("(run.created_at, run.run_id) < (%s, %s::uuid)")
            params += [created_at, run_id]
        rows = await db.fetch(
            f"SELECT {COLS} FROM run JOIN thread USING (thread_id) WHERE {' AND '.join(where)} "
            "ORDER BY run.created_at desc, run.run_id desc LIMIT %s OFFSET %s",
            [*params, opt(request, "limit") or 10, opt(request, "offset") or 0],
        )
        fields = _select_fields(request.select) if request.select else None
        return pb.SearchRunsResponse(runs=[run_to_proto(r, fields) for r in rows])

    async def Count(self, request, context):
        where, params = ["thread_id = %s"], [request.thread_id.value]
        if request.statuses:
            where.append("status = ANY(%s)")
            params.append(list(request.statuses))
        row = await db.fetchrow(
            f"SELECT COUNT(*) AS n FROM run WHERE {' AND '.join(where)}",
            params,
        )
        return pb.CountResponse(count=row["n"])

    async def Delete(self, request, context):
        """A run that is executing is not deleted here: its worker is told to roll back, and
        settling that rollback (Threads.SetJointStatus) removes the row."""
        rid, tid = request.run_id.value, request.thread_id.value
        f, p = auth_filter_sql(request.filters, "thread.metadata")
        async with db.tx() as c:
            if (
                await db.fetchrow(
                    f"SELECT 1 FROM run JOIN thread USING (thread_id) WHERE run_id = %s AND thread_id = %s AND {f} FOR UPDATE OF run",
                    [rid, tid, *p],
                    c=c,
                )
                is None
            ):
                await not_found(context, "run", rid)
            # The thread row is left alone; its status is settled by the next SetJointStatus/cancel.
            deleted = await db.fetch(
                "DELETE FROM run WHERE run_id = %s AND thread_id = %s AND status <> 'running' "
                f"RETURNING {runstatus.CHANGED}",
                (rid, tid),
                c=c,
            )
            if deleted:
                await checkpoint.delete_for_runs([rid], c=c)
            else:
                await db.execute(
                    "UPDATE run SET cancel_action = 'rollback', cancel_reason = 'run deleted', updated_at = NOW() "
                    "WHERE run_id = %s AND status = 'running'",
                    (rid,),
                    c=c,
                )
        if deleted:
            await runstatus.publish_deleted(deleted)
        else:
            await control.signal(tid, rid, "rollback", "run deleted")
        return pb.UUID(value=rid)

    async def SetStatus(self, request, context):
        row = await db.fetchrow(
            f"UPDATE run SET status = %s, updated_at = NOW(), {runstatus.BUMP} WHERE run_id = %s "
            f"RETURNING {runstatus.CHANGED}, created_at, priority",
            (RUN_STATUS_NAME.get(request.status, "pending"), request.run_id.value),
        )
        if row is not None:
            await runstatus.publish([row])
            if row["status"] == "pending":
                await queue.enqueue_rows([row])
        return Empty()

    async def Requeue(self, request, context):
        """A worker drained a run at shutdown: count the drain, make it claimable again.
        A run that was being cancelled is settled as cancelled instead."""
        rid = request.run_id.value
        async with db.tx() as c:
            await db.execute("UPDATE run SET drains = drains + 1 WHERE run_id = %s", (rid,), c=c)
            row = await db.fetchrow(
                f"UPDATE run SET status = 'pending', updated_at = NOW(), {runstatus.BUMP} "
                f"WHERE run_id = %s AND cancel_action IS NULL RETURNING {runstatus.CHANGED}, created_at, priority",
                (rid,),
                c=c,
            )
        if row is not None:
            await runstatus.publish([row])
            await queue.enqueue_rows([row])
        else:
            await settle_cancelled(rid)
        return Empty()

    # -- queue -----------------------------------------------------------------
    async def Next(self, request, context):
        rows = await queue.next_runs(int(request.limit or 1), bool(request.wait))
        resp = pb.NextRunResponse()
        for row in rows:
            item = resp.runs.add()
            item.run.CopyFrom(run_to_proto(row))
            item.attempt = row["attempts"]
            item.drains = row["drains"] or 0
        return resp

    async def Stats(self, request, context):
        row = await db.fetchrow("""
            select count(*) as n_pending,
                (select count(*) from run where status = 'running') as n_running,
                extract(epoch from max(now() - pending.created_at)) as wait_max,
                extract(epoch from percentile_cont(0.5) within group (order by now() - pending.created_at)) as wait_med,
                extract(epoch from max(now() - pending.created_at) filter (
                    where pending.created_at < now() and running.thread_id is null)) as unblocked_max
            from run pending
            left join run running on running.thread_id = pending.thread_id and running.status = 'running'
            where pending.status = 'pending'""")
        out = pb.RunStats(n_pending=row["n_pending"], n_running=row["n_running"])
        for col, field in (
            ("wait_max", "pending_runs_wait_time_max_secs"),
            ("wait_med", "pending_runs_wait_time_med_secs"),
            ("unblocked_max", "pending_unblocked_runs_wait_time_max_secs"),
        ):
            if row[col] is not None:
                setattr(out, field, float(row[col]))
        return out

    async def PoolStats(self, request, context):
        out = pb.ConnectionPoolStats()
        s = db.pool().get_stats()
        out.postgres.CopyFrom(
            pb.PostgresPoolStats(
                pool_max=s.get("pool_max", 0),
                pool_size=s.get("pool_size", 0),
                pool_available=s.get("pool_available", 0),
                requests_queued=s.get("requests_queued", 0),
                requests_errors=s.get("requests_errors", 0),
            ),
        )
        cp = rds.client().connection_pool
        out.redis.CopyFrom(
            pb.RedisPoolStats(
                idle_connections=len(getattr(cp, "_available_connections", [])),
                in_use_connections=len(getattr(cp, "_in_use_connections", [])),
                max_connections=getattr(cp, "max_connections", 0) or 0,
            ),
        )
        return out

    async def PrometheusMetrics(self, request, context):
        row = await db.fetchrow(
            "select count(*) filter (where status = 'pending') as p, count(*) filter (where status = 'running') as r from run",
        )
        body = (
            "# TYPE lg_core_runs_pending gauge\n"
            f"lg_core_runs_pending {row['p']}\n"
            "# TYPE lg_core_runs_running gauge\n"
            f"lg_core_runs_running {row['r']}\n"
        )
        return pb.PrometheusMetricsResponse(body=body.encode())

    async def Sweep(self, request, context):
        from server.core_server.background import sweep_runs

        ids = await sweep_runs()
        return pb.SweepRunsResponse(run_ids=[pb.UUID(value=str(i)) for i in ids])

    # -- cancel ----------------------------------------------------------------
    async def Cancel(self, request, context):
        action = "rollback" if opt(request, "action") == eca.rollback else "interrupt"
        reason = opt(request, "reason") or ""
        f, p = auth_filter_sql(request.filters, "thread.metadata")
        base = f"SELECT run.run_id, run.thread_id, run.status FROM run JOIN thread USING (thread_id) WHERE {f}"
        if request.HasField("run_ids"):
            rows = await db.fetch(
                base + " AND run_id = ANY(%s::uuid[]) AND thread_id = %s",
                [*p, [u.value for u in request.run_ids.run_ids], request.run_ids.thread_id.value],
            )
            if not rows:
                await context.abort(grpc.StatusCode.NOT_FOUND, "no matching runs to cancel")
        else:
            st = request.status.status
            statuses = {
                pb.CancelRunStatus.CANCEL_RUN_STATUS_PENDING: ["pending"],
                pb.CancelRunStatus.CANCEL_RUN_STATUS_RUNNING: ["running"],
            }.get(st, ["pending", "running"])
            rows = await db.fetch(base + " AND run.status = ANY(%s)", [*p, statuses])
            if not rows:
                await context.abort(grpc.StatusCode.NOT_FOUND, "no matching runs to cancel")
        if reason.startswith("taken:"):
            # The active run absorbs this run's input, which only works for a run
            # that has not started: a running one is neither taken nor cancelled.
            rows = [r for r in rows if r["status"] == "pending"]
            if not await cancel_runs(rows, action, reason):
                await context.abort(grpc.StatusCode.NOT_FOUND, "run is no longer pending")
            return Empty()
        await cancel_runs(rows, action, reason)
        return Empty()

    async def CancelAcceptedBefore(self, request, context):
        """Used while draining a deployment: cancel runs accepted before a cutoff."""
        cutoff = from_ts(request, "accepted_before")
        rows = await db.fetch(
            "SELECT run_id, thread_id, status FROM run WHERE status IN ('pending','running') AND created_at < %s",
            (cutoff,),
        )
        await cancel_runs(rows, "interrupt", request.reason or "")
        return pb.CancelAcceptedBeforeResponse(
            not_yet_reached=sum(1 for r in rows if r["status"] == "pending"),
            finishing=sum(1 for r in rows if r["status"] == "running"),
        )

    # -- streaming -------------------------------------------------------------
    async def Publish(self, request, context):
        try:
            await streamer.publish(
                request.thread_id.value,
                uid(request, "run_id"),
                request.event_type,
                request.message,
                publisher_id=opt(request, "publisher_id") or "",
                seq=opt(request, "seq"),
            )
        except ValueError as e:
            await invalid(context, str(e))
        return Empty()

    async def MarkDone(self, request, context):
        await control.mark_done(request.thread_id.value, request.run_id.value)
        return Empty()

    async def Enter(self, request, context):
        async for action, reason in control.enter(request.thread_id.value, request.run_id.value):
            ev = pb.ControlEvent(action=ecs.rollback if action == "rollback" else ecs.interrupt)
            if reason:
                ev.reason = reason
            yield ev

    async def Stream(self, request_iterator, context):
        """Bidi: client sends `subscribe` (start buffering live events), creates the
        run, then sends `join` (deliver events until the run's `done` marker)."""
        sub: streamer.Subscription | None = None
        tid = rid = None
        join = None
        try:
            async for msg in request_iterator:
                if msg.HasField("subscribe"):
                    tid, rid = msg.subscribe.thread_id.value, msg.subscribe.run_id.value
                    sub = streamer.Subscription(tid, rid)
                    await sub.open()
                    yield pb.StreamEvent(event_type="control", message=b"subscribed")
                elif msg.HasField("join"):
                    join = msg.join
                    break
            if sub is None or join is None:
                return

            # Ownership gate: the API skips its own read check on some join paths
            # (e.g. resume with Last-Event-ID) and relies on the filters sent here.
            if join.filters:
                f, p = auth_filter_sql(join.filters)
                if (
                    await db.fetchrow(
                        f"SELECT 1 FROM thread WHERE thread_id = %s AND {f}",
                        [tid, *p],
                    )
                    is None
                ):
                    if not join.ignore_run_not_found:
                        yield pb.StreamEvent(
                            event_type="error",
                            message=dumps(
                                {
                                    "message": f"Run with ID '{rid}' not found. Please verify the ID is correct and the run "
                                    "hasn't been deleted or expired.",
                                    "status_code": 404,
                                },
                            ),
                        )
                    return

            async def run_status():
                row = await db.fetchrow(
                    "SELECT status FROM run WHERE run_id = %s AND thread_id = %s",
                    (rid, tid),
                )
                return row["status"] if row else None

            # Reported in-band so an SSE client that is already streaming sees a proper error event.
            missing = pb.StreamEvent(
                event_type="error",
                message=dumps(
                    {
                        "message": f"Run with ID '{rid}' not found. Please verify the ID is correct and the run "
                        "hasn't been deleted or expired.",
                        "status_code": 404,
                    },
                ),
            )
            status = await run_status()
            if status is None and not join.ignore_run_not_found:
                yield missing
                return

            modes = {STREAM_MODE_NAME.get(m) for m in join.stream_modes}
            modes.discard(None)
            if "messages-tuple" in modes:
                modes.add("messages")

            def keep(event: str) -> bool:
                if event == "control":
                    return False
                if not modes:
                    return True
                base = event.split("|", 1)[0].split("/", 1)[0]
                return base in modes or base in ("metadata", "error", "end", "feedback")

            last = (0, 0)
            if opt(join, "last_event_id") is not None:
                for sid, event, message, _ in await streamer.replay(tid, rid, join.last_event_id):
                    last = max(last, streamer.id_key(sid))
                    if streamer.is_done(event, message):
                        return
                    if keep(event):
                        yield pb.StreamEvent(event_type=event, message=message, stream_id=sid)
            # A finished (or vanished) run publishes nothing more: flush what was buffered and stop.
            idle = 0.05 if status is None or status in FINAL else 5.0
            async for ev in sub.events(idle_timeout=idle):
                if ev is None:
                    status = await run_status()
                    if status is None or status in FINAL:
                        if idle < 1:
                            return
                        idle = 0.05  # one short grace read, then stop
                        async for ev2 in sub.events(idle_timeout=0.2):
                            if ev2 is None:
                                if status is None and not join.ignore_run_not_found:
                                    yield missing  # deleted while this reader waited
                                return
                            if streamer.is_done(ev2[1], ev2[2]):
                                return
                            if streamer.id_key(ev2[0]) > last and keep(ev2[1]):
                                yield pb.StreamEvent(
                                    event_type=ev2[1],
                                    message=ev2[2],
                                    stream_id=ev2[0],
                                )
                    continue
                sid, event, message, _ = ev
                if streamer.id_key(sid) <= last:
                    continue
                if streamer.is_done(event, message):
                    return
                if keep(event):
                    yield pb.StreamEvent(event_type=event, message=message, stream_id=sid)
        finally:
            if sub is not None:
                await sub.close()


def ttl_config_from(request) -> tuple[str, float] | None:
    """CreateRunRequest carries the TTL in `thread_ttl` (same message as threads' `ttl`)."""
    t = opt(request, "thread_ttl")
    if t is None or not opt(t, "default_ttl"):
        return None
    from server.core_server.servers.threads import _TTL_STRATEGY

    return _TTL_STRATEGY.get(t.strategy, "delete"), float(t.default_ttl)
