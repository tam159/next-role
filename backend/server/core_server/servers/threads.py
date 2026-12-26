"""Threads service (Go: threadsServerImpl + threadsRepoImpl).

`thread.status` is derived, never set directly: `busy` while the thread has a
pending/running run, else `error` (last run failed), `interrupted` (the last
checkpoint still has `next` tasks) or `idle`.  0.19.1 persists the two inputs
of that decision in `thread.failed` / `thread.has_next` so the status can be
recomputed later (e.g. after a pending run is cancelled) without the checkpoint.
"""

from __future__ import annotations

import logging
import re

import grpc
import meteorjson
from google.protobuf.empty_pb2 import Empty

from server.core_server import checkpoint, db, queue, streamer
from server.core_server.convert import (
    THREAD_FIELDS,
    THREAD_STATUS_NAME,
    auth_filter_sql,
    dumps,
    from_ts,
    jsonb,
    loads,
    new_uuid,
    not_found,
    opt,
    thread_to_proto,
    ts,
    uid,
)
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto import enum_thread_stream_mode_pb2 as etsm
from server.grpc_common.proto.core_api_pb2_grpc import ThreadsServicer

logger = logging.getLogger(__name__)

BASE_COLS = "thread_id, created_at, updated_at, state_updated_at, status, priority, fairness_group"
ALL_COLS = BASE_COLS + ', metadata, config, "values", interrupts, error'
_SORT = {
    pb.ThreadsSortBy.THREADS_SORT_BY_THREAD_ID: "thread_id",
    pb.ThreadsSortBy.THREADS_SORT_BY_CREATED_AT: "created_at",
    pb.ThreadsSortBy.THREADS_SORT_BY_UPDATED_AT: "updated_at",
    pb.ThreadsSortBy.THREADS_SORT_BY_STATUS: "status",
    pb.ThreadsSortBy.THREADS_SORT_BY_STATE_UPDATED_AT: "COALESCE(state_updated_at, updated_at)",
}
_TTL_STRATEGY = {
    pb.ThreadTTLStrategy.THREAD_TTL_STRATEGY_DELETE: "delete",
    pb.ThreadTTLStrategy.THREAD_TTL_STRATEGY_KEEP_LATEST: "keep_latest",
}
_INFLIGHT = "SELECT 1 FROM run WHERE run.thread_id = thread.thread_id AND run.status IN ('pending', 'running')"


def status_expr(
    failed: bool | None = None,
    has_next: bool | None = None,
    exclude_run: bool = False,
) -> str:
    """SQL for the derived thread status.  `None` means "use the stored column"."""
    f = (
        "(COALESCE(thread.failed, FALSE) AND thread.error IS NOT NULL)"
        if failed is None
        else str(failed).upper()
    )
    n = "(thread.has_next IS TRUE)" if has_next is None else str(has_next).upper()
    unknown = " OR ".join(
        [
            "thread.failed IS NULL" if failed is None else "FALSE",
            "thread.has_next IS NULL" if has_next is None else "FALSE",
        ],
    )
    excl = " AND run.run_id NOT IN (%s)" if exclude_run else ""
    return (
        f"CASE WHEN EXISTS({_INFLIGHT}{excl}) THEN 'busy' WHEN {f} THEN 'error' WHEN {n} THEN 'interrupted' "
        f"WHEN ({unknown}) THEN (CASE WHEN thread.status = 'busy' THEN 'idle' ELSE thread.status END) ELSE 'idle' END"
    )


_RECREATE_TTL = (
    "INSERT INTO thread_ttl (thread_id,strategy,ttl_minutes,created_at) "
    "SELECT thread_id, configured_ttl_strategy, configured_ttl_minutes, CURRENT_TIMESTAMP AT TIME ZONE 'UTC' "
    "FROM thread WHERE thread_id = %s AND configured_ttl_strategy IS NOT NULL AND configured_ttl_minutes IS NOT NULL "
    "ON CONFLICT (thread_id, strategy) DO UPDATE SET ttl_minutes = excluded.ttl_minutes, "
    "created_at = CASE WHEN excluded.strategy = 'keep_latest' THEN excluded.created_at ELSE thread_ttl.created_at END"
)


def _mask(request) -> set[str] | None:
    """FieldMask paths -> selected JSON fields (None = all)."""
    m = opt(request, "read_mask")
    if m is None:
        return None
    return {p for p in m.paths if p in THREAD_FIELDS}


def _cols(fields: set[str] | None) -> str:
    if fields is None:
        return ALL_COLS
    return ", ".join([BASE_COLS, *(f'"{f}"' for f in THREAD_FIELDS if f in fields)])


def ttl_config(request) -> tuple[str, float] | None:
    t = opt(request, "ttl")
    if t is None or not opt(t, "default_ttl"):
        return None
    return _TTL_STRATEGY.get(t.strategy, "delete"), float(t.default_ttl)


async def upsert_ttl(c, thread_id: str, strategy: str, minutes: float) -> None:
    await db.execute(
        "UPDATE thread SET configured_ttl_strategy = %s, configured_ttl_minutes = %s WHERE thread_id = %s",
        (strategy, minutes, thread_id),
        c=c,
    )
    await db.execute(
        "INSERT INTO thread_ttl (thread_id,strategy,ttl_minutes,created_at) VALUES (%s,%s,%s,CURRENT_TIMESTAMP AT TIME ZONE 'UTC') "
        "ON CONFLICT (thread_id, strategy) DO UPDATE SET ttl_minutes = excluded.ttl_minutes, "
        "created_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC'",
        (thread_id, strategy, minutes),
        c=c,
    )


async def delete_threads(thread_ids: list, *, sync_checkpoints: bool = False) -> list:
    """Delete threads, their runs and (deferred) their checkpoints.

    Checkpoint rows are not deleted inline: their keys go to
    `checkpoint_delete_queue` and a background worker removes them in batches,
    so deleting a thread with a long history stays fast.
    """
    if not thread_ids:
        return []
    async with db.tx() as c:
        rows = await db.fetch(
            "DELETE FROM thread WHERE thread_id = ANY(%s::uuid[]) RETURNING thread_id, status",
            (thread_ids,),
            c=c,
        )
        gone = [r["thread_id"] for r in rows]
        if gone:
            await db.execute("DELETE FROM run WHERE thread_id = ANY(%s::uuid[])", (gone,), c=c)
            if sync_checkpoints:
                await checkpoint.delete_for_threads(gone, c=c)
            else:
                await checkpoint.enqueue_thread_delete(gone, c=c)
    for tid in gone:
        try:
            await streamer.delete_cached_events(str(tid))
        except Exception:
            logger.exception("failed to drop cached events thread_id=%s", tid)
    return gone


_SEG = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(-?\d+)\]")


def _extract_path(path: str) -> tuple[str, list[str]] | None:
    """`values.messages[-1].content` -> ("values", ["messages", "-1", "content"])."""
    parts = [m.group(1) or m.group(2) for m in _SEG.finditer(path)]
    if not parts or parts[0] not in ("values", "metadata", "interrupts", "config"):
        return None
    return parts[0], parts[1:]


def _search_where(request) -> tuple[str, list]:
    sql, params = auth_filter_sql(request.filters)
    where = [sql]
    for field, column in (("metadata_json", "metadata"), ("values_json", '"values"')):
        if opt(request, field) and (val := loads(getattr(request, field))):
            where.append(f"({column} @> %s)")
            params.append(jsonb(val))
    if opt(request, "exclude_metadata_json") and (val := loads(request.exclude_metadata_json)):
        where.append("NOT (metadata @> %s)")
        params.append(jsonb(val))
    if opt(request, "status") is not None:
        where.append("status = %s")
        params.append(THREAD_STATUS_NAME.get(request.status, "idle"))
    for field, expr in (
        ("created_after", "created_at >= %s"),
        ("created_before", "created_at <= %s"),
        ("state_updated_after", "COALESCE(state_updated_at, updated_at) >= %s"),
        ("state_updated_before", "COALESCE(state_updated_at, updated_at) <= %s"),
    ):
        if (dt := from_ts(request, field)) is not None:
            where.append(expr)
            params.append(dt)
    return " AND ".join(where), params


class ThreadsServer(ThreadsServicer):
    async def Get(self, request, context):
        tid = request.thread_id.value
        fields = _mask(request)
        f, p = auth_filter_sql(request.filters)
        row = await db.fetchrow(
            f"SELECT {_cols(fields)} FROM thread WHERE thread_id = %s AND {f}",
            [tid, *p],
        )
        if row is None:
            await not_found(context, "thread", tid)
        t = thread_to_proto(row, fields)
        if opt(request, "include_ttl"):
            ttl = await db.fetchrow(
                "SELECT strategy, ttl_minutes, expires_at FROM thread_ttl WHERE thread_id = %s ORDER BY expires_at LIMIT 1",
                (tid,),
            )
            if ttl:
                t.ttl.CopyFrom(
                    pb.ThreadTTLInfo(
                        strategy=next(
                            (k for k, v in _TTL_STRATEGY.items() if v == ttl["strategy"]),
                            0,
                        ),
                        ttl_minutes=float(ttl["ttl_minutes"]),
                        expires_at=ts(ttl["expires_at"]),
                    ),
                )
        return t

    async def Create(self, request, context):
        tid = uid(request, "thread_id") or new_uuid()
        meta = loads(request.metadata_json) if opt(request, "metadata_json") else {}
        ttl = ttl_config(request)
        async with db.tx() as c:
            # Respect auth filters on the re-select: a conflicting thread the caller
            # does not own reports a conflict, never silent adoption of its contents.
            f, p = auth_filter_sql(request.filters)
            existing = await db.fetchrow(
                f"SELECT {ALL_COLS}, ({f}) AS owned FROM thread WHERE thread_id = %s",
                [*p, tid],
                c=c,
            )
            if existing is not None:
                if request.if_exists == pb.OnConflictBehavior.DO_NOTHING and existing.pop("owned"):
                    return thread_to_proto(existing)
                await context.abort(
                    grpc.StatusCode.ALREADY_EXISTS,
                    f"conflict: thread {tid} already exists",
                )
            row = await db.fetchrow(
                "INSERT INTO thread (thread_id,metadata,status,state_updated_at) VALUES (%s,%s,'idle',NOW()) "
                f"ON CONFLICT (thread_id) DO NOTHING RETURNING {ALL_COLS}",
                (tid, jsonb(meta)),
                c=c,
            )
            if ttl:
                await upsert_ttl(c, tid, *ttl)
        return thread_to_proto(row)

    async def Patch(self, request, context):
        tid = request.thread_id.value
        meta = loads(request.metadata_json) if opt(request, "metadata_json") else {}
        f, p = auth_filter_sql(request.filters)
        fields = _mask(request)
        async with db.tx() as c:
            row = await db.fetchrow(
                f"UPDATE thread SET metadata = metadata || %s, updated_at = NOW() WHERE thread_id = %s AND {f} "
                f"RETURNING {_cols(fields)}",
                [jsonb(meta), tid, *p],
                c=c,
            )
            if row is None:
                await not_found(context, "thread", tid)
            if ttl := ttl_config(request):
                await upsert_ttl(c, tid, *ttl)
        return thread_to_proto(row, fields)

    async def Delete(self, request, context):
        tid = request.thread_id.value
        f, p = auth_filter_sql(request.filters)
        if (
            await db.fetchrow(f"SELECT 1 FROM thread WHERE thread_id = %s AND {f}", [tid, *p])
            is None
        ):
            await not_found(context, "thread", tid)
        gone = await delete_threads([tid], sync_checkpoints=bool(request.sync_checkpoint_delete))
        if not gone:
            await not_found(context, "thread", tid)
        return pb.UUID(value=tid)

    async def Search(self, request, context):
        where, params = _search_where(request)
        if request.ids:
            where += " AND thread_id = ANY(%s::uuid[])"
            params.append([u.value for u in request.ids])
        col = _SORT.get(request.sort_by, "created_at") if opt(request, "sort_by") else "created_at"
        direction = "asc" if opt(request, "sort_order") == pb.SortOrder.ASC else "desc"
        limit, offset = opt(request, "limit") or 10, opt(request, "offset") or 0
        fields = {s for s in request.select if s in THREAD_FIELDS} if request.select else None
        extract = {name: _extract_path(path) for name, path in request.extract.items()}
        # Page on the narrow columns first, then join the wide JSON columns for just that page.
        order = f"{col} {direction}, thread_id DESC"
        extra = [f't."{c}"' for c in THREAD_FIELDS if fields is None or c in fields]
        for i, parsed in enumerate(extract.values()):
            if parsed:
                extra.append(f't."{parsed[0]}" #> %s AS x{i}')
        sql = (
            f"SELECT sub.*{''.join(', ' + e for e in extra)} FROM (SELECT {BASE_COLS} FROM thread WHERE {where} "
            f"ORDER BY {order} LIMIT %s OFFSET %s) AS sub JOIN thread t USING (thread_id) "
            f"ORDER BY sub.{col if '(' not in col else 'state_updated_at'} {direction}, sub.thread_id DESC"
        )
        path_params = [parsed[1] for parsed in extract.values() if parsed]
        rows = await db.fetch(sql, [*path_params, *params, limit, offset])
        out = []
        for r in rows:
            if extract:
                r["extracted"] = {name: r.get(f"x{i}") for i, name in enumerate(extract)}
            out.append(thread_to_proto(r, fields))
        return pb.SearchThreadsResponse(threads=out)

    async def Count(self, request, context):
        where, params = _search_where(request)
        row = await db.fetchrow(f"SELECT COUNT(*) AS n FROM thread WHERE {where}", params)
        return pb.CountResponse(count=row["n"])

    async def GetGraphID(self, request, context):
        row = await db.fetchrow(
            "SELECT kwargs -> 'config' -> 'configurable' ->> 'graph_id' AS graph_id FROM run "
            "WHERE run.thread_id = %s ORDER BY run.run_id DESC LIMIT 1",
            (request.thread_id.value,),
        )
        resp = pb.GetGraphIDResponse()
        if row and row["graph_id"]:
            resp.graph_id = row["graph_id"]
        return resp

    async def SetStatus(self, request, context):
        """State was edited outside a run (POST /threads/{id}/state): refresh values + status."""
        tid = request.thread_id.value
        cp = opt(request, "checkpoint")
        exc = opt(request, "exception_json")
        async with db.tx() as c:
            cur = await db.fetchrow("SELECT status FROM thread WHERE thread_id = %s", (tid,), c=c)
            if cur is None:
                await not_found(context, "thread", tid)
            expected = [THREAD_STATUS_NAME.get(s) for s in request.expected_status]
            if expected and cur["status"] not in expected:
                return Empty()
            has_next = bool(cp.next) if cp is not None else False
            failed = bool(exc)
            await db.execute(
                f"UPDATE thread SET updated_at = NOW(), state_updated_at = NOW(), status = {status_expr(failed, has_next)}, "
                'error = %s, failed = %s, "values" = %s, interrupts = %s, has_next = %s WHERE thread_id = %s',
                (
                    exc if failed else None,
                    failed,
                    jsonb(
                        loads(cp.values_json, None) if cp is not None and cp.values_json else None,
                    ),
                    jsonb(
                        loads(cp.interrupts_json) if cp is not None and cp.interrupts_json else {},
                    ),
                    has_next,
                    tid,
                ),
                c=c,
            )
            await db.execute(_RECREATE_TTL, (tid,), c=c)
        return Empty()

    async def SetJointStatus(self, request, context):
        """A worker finished an attempt: settle the run row and the thread row together."""
        tid, rid, run_status = request.thread_id.value, request.run_id.value, request.run_status
        cp = opt(request, "checkpoint")
        exc = opt(request, "exception_json")
        graph_meta = jsonb({"graph_id": request.graph_id} if request.graph_id else {})
        next_run = None
        async with db.tx() as c:
            await db.fetchrow(
                "SELECT thread_id, status, cancel_action, cancel_reason FROM run WHERE run_id = %s",
                (rid,),
                c=c,
            )
            if run_status == "rollback":
                # A rolled-back run leaves no trace: the run row and its checkpoints go.
                await checkpoint.delete_for_runs([rid], c=c)
                await db.execute(
                    "DELETE FROM run WHERE run_id = %s AND thread_id = %s",
                    (rid, tid),
                    c=c,
                )
                row = await db.fetchrow(
                    f"UPDATE thread SET updated_at = NOW(), state_updated_at = NOW(), status = {status_expr(False, None)}, "
                    "error = %s, failed = %s, metadata = metadata || %s WHERE thread_id = %s RETURNING status",
                    (None, False, graph_meta, tid),
                    c=c,
                )
            else:
                # A run whose cancellation was requested ends `interrupted` even if it raced to completion.
                await db.execute(
                    "UPDATE run SET status = CASE WHEN cancel_action IS NULL THEN %s ELSE %s END, updated_at = NOW() "
                    "WHERE run_id = %s",
                    (run_status, "interrupted", rid),
                    c=c,
                )
                failed = bool(exc) and run_status in ("error", "timeout")
                if cp is not None:
                    has_next = bool(cp.next)
                    row = await db.fetchrow(
                        "UPDATE thread SET updated_at = NOW(), state_updated_at = NOW(), "
                        f"status = {status_expr(failed, has_next, exclude_run=True)}, "
                        'error = %s, failed = %s, "values" = %s, interrupts = %s, has_next = %s, '
                        "metadata = metadata || %s WHERE thread_id = %s RETURNING status",
                        (
                            rid,
                            exc if failed else None,
                            failed,
                            jsonb(loads(cp.values_json, None) if cp.values_json else None),
                            jsonb(loads(cp.interrupts_json) if cp.interrupts_json else {}),
                            has_next,
                            graph_meta,
                            tid,
                        ),
                        c=c,
                    )
                else:
                    row = await db.fetchrow(
                        "UPDATE thread SET updated_at = NOW(), state_updated_at = NOW(), "
                        f"status = {status_expr(failed, None, exclude_run=True)}, "
                        "error = %s, failed = %s, metadata = metadata || %s WHERE thread_id = %s RETURNING status",
                        (rid, exc if failed else None, failed, graph_meta, tid),
                        c=c,
                    )
            await db.execute(_RECREATE_TTL, (tid,), c=c)
            if row is not None and row["status"] == "busy":
                # More runs are waiting on this thread: hand its ticket back to the queue.
                next_run = await db.fetchrow(
                    "SELECT run_id, thread_id, created_at, priority FROM run WHERE status = 'pending' AND thread_id = %s "
                    "ORDER BY created_at ASC LIMIT 1",
                    (tid,),
                    c=c,
                )
        if next_run is not None:
            await queue.enqueue_rows([next_run])
        return Empty()

    async def Copy(self, request, context):
        src = request.thread_id.value
        f, p = auth_filter_sql(request.filters)
        new = new_uuid()
        async with db.tx() as c:
            row = await db.fetchrow(
                'INSERT INTO thread (thread_id,metadata,status,config,"values",interrupts,error,has_next,failed,'
                "configured_ttl_strategy,configured_ttl_minutes) "
                'SELECT %s, metadata, status, config, "values", interrupts, error, has_next, failed, '
                f"configured_ttl_strategy, configured_ttl_minutes FROM thread WHERE {f} AND thread_id = %s "
                f"RETURNING {ALL_COLS}",
                [new, *p, src],
                c=c,
            )
            if row is None:
                await not_found(context, "thread", src)
            st = await db.fetchrow(
                f"UPDATE thread SET status = {status_expr()} WHERE thread_id = %s RETURNING status",
                (new,),
                c=c,
            )
            row["status"] = st["status"]
            await checkpoint.copy_thread(src, new, c=c)
            await db.execute(_RECREATE_TTL, (new,), c=c)
        return thread_to_proto(row)

    async def Storage(self, request, context):
        tid = request.thread_id.value
        f, p = auth_filter_sql(request.filters)
        if (
            await db.fetchrow(f"SELECT 1 FROM thread WHERE thread_id = %s AND {f}", [tid, *p])
            is None
        ):
            await not_found(context, "thread", tid)
        chans = await db.fetch(
            "SELECT channel, count(*) AS versions, coalesce(sum(pg_column_size(blob)), 0) AS bytes "
            "FROM checkpoint_blobs WHERE thread_id = %s GROUP BY channel ORDER BY channel",
            (tid,),
        )
        writes = await db.fetchrow(
            "SELECT count(*) AS count, coalesce(sum(pg_column_size(blob)), 0) AS bytes FROM checkpoint_writes WHERE thread_id = %s",
            (tid,),
        )
        cps = await db.fetchrow(
            "SELECT count(*) AS count, coalesce(sum(pg_column_size(checkpoint) + pg_column_size(metadata)), 0) AS bytes "
            "FROM checkpoints WHERE thread_id = %s",
            (tid,),
        )
        chans.sort(key=lambda r: -r["bytes"])
        cv_count, cv_bytes = sum(r["versions"] for r in chans), sum(r["bytes"] for r in chans)
        return pb.ThreadStorage(
            total_bytes=cps["bytes"] + cv_bytes + writes["bytes"],
            checkpoints=pb.StorageTotals(count=cps["count"], bytes=cps["bytes"]),
            channel_values=pb.ChannelValuesStorage(
                count=cv_count,
                bytes=cv_bytes,
                by_channel=[
                    pb.ChannelStorage(
                        channel=r["channel"],
                        versions=r["versions"],
                        bytes=r["bytes"],
                    )
                    for r in chans
                ],
            ),
            pending_writes=pb.StorageTotals(count=writes["count"], bytes=writes["bytes"]),
        )

    async def Stream(self, request, context):
        """Follow every run of a thread (GET /threads/{id}/stream).  Never ends on its own."""
        tid = request.thread_id.value
        # Ownership gate before any subscription: without it, any authenticated
        # caller could stream another user's live events (token-by-token message
        # content included) by thread id.  The API relies on this check for the
        # v1 thread stream; it is skipped only when no auth filters are sent.
        if request.filters:
            f, p = auth_filter_sql(request.filters)
            if (
                await db.fetchrow(f"SELECT 1 FROM thread WHERE thread_id = %s AND {f}", [tid, *p])
                is None
            ):
                await not_found(context, "thread", tid)
        modes = {etsm.ThreadStreamMode.Name(m) for m in request.stream_modes}

        def keep(event: str, message: bytes) -> bool:
            if event == "control":
                return False
            if not modes:
                return True
            if event == "state_update":
                return "state_update" in modes
            if event == "metadata":
                try:
                    d = meteorjson.loads(message)
                    if isinstance(d, dict) and (d.get("status") == "run_done" or "attempt" in d):
                        return "lifecycle" in modes
                except meteorjson.JSONDecodeError:
                    pass
            return "run_modes" in modes

        def convert(ev):
            sid, event, message, rid = ev
            if streamer.is_done(
                event,
                message,
            ):  # surfaced as a lifecycle event on the thread stream
                event, message = "metadata", dumps({"run_id": rid, "status": "run_done"})
            if not keep(event, message):
                return None
            out = pb.StreamEvent(event_type=event, message=message, stream_id=sid)
            if rid and rid != "*":
                out.run_id = rid
            return out

        sub = streamer.Subscription(tid, None)
        await sub.open()
        try:
            last = (0, 0)
            if opt(request, "last_event_id"):
                for ev in await streamer.replay_thread(tid, request.last_event_id):
                    last = max(last, streamer.id_key(ev[0]))
                    if (out := convert(ev)) is not None:
                        yield out
            async for ev in sub.events(idle_timeout=30):
                if ev is None or streamer.id_key(ev[0]) <= last:
                    continue
                if (out := convert(ev)) is not None:
                    yield out
        finally:
            await sub.close()
