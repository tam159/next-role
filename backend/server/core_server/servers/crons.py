"""Crons service (Go: cronsServerImpl + cronsRepoImpl).

The core only stores schedules and answers "which crons are due?" (`Next`);
the Python scheduler creates the runs and then calls `SetNextRunDate`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter
from google.protobuf.empty_pb2 import Empty

from server.core_server import db
from server.core_server.convert import (
    auth_filter_sql,
    cron_payload_to_dict,
    cron_to_proto,
    from_ts,
    invalid,
    jsonb,
    loads,
    new_uuid,
    not_found,
    opt,
    ts,
    uid,
)
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto import enum_cron_on_run_completed_pb2 as ecc
from server.grpc_common.proto.core_api_pb2_grpc import CronsServicer

COLS = (
    "cron_id, assistant_id, thread_id, user_id, schedule, payload, metadata, next_run_date, end_time, "
    "on_run_completed, enabled, timezone, created_at, updated_at"
)
_SORT = {
    pb.CronsSortBy.CRONS_SORT_BY_CRON_ID: "cron_id",
    pb.CronsSortBy.CRONS_SORT_BY_ASSISTANT_ID: "assistant_id",
    pb.CronsSortBy.CRONS_SORT_BY_THREAD_ID: "thread_id",
    pb.CronsSortBy.CRONS_SORT_BY_NEXT_RUN_DATE: "next_run_date",
    pb.CronsSortBy.CRONS_SORT_BY_END_TIME: "end_time",
    pb.CronsSortBy.CRONS_SORT_BY_CREATED_AT: "created_at",
    pb.CronsSortBy.CRONS_SORT_BY_UPDATED_AT: "updated_at",
}


def next_run_date(schedule: str, tz: str | None) -> datetime:
    now = datetime.now(ZoneInfo(tz) if tz else timezone.utc)
    return croniter(schedule, now).get_next(datetime).astimezone(timezone.utc)


def _where(request) -> tuple[str, list]:
    f, p = auth_filter_sql(request.filters, "cron.metadata")
    where, params = [f], list(p)
    if request.thread_filters:
        tf, tp = auth_filter_sql(request.thread_filters, "thread.metadata")
        where.append(f"(cron.thread_id IS NULL OR {tf})")
        params += tp
    for field in ("assistant_id", "thread_id"):
        if v := uid(request, field):
            where.append(f"cron.{field} = %s")
            params.append(v)
    if (
        request.DESCRIPTOR.fields_by_name.get("enabled") is not None
        and opt(request, "enabled") is not None
    ):
        where.append("cron.enabled = %s")
        params.append(request.enabled)
    if opt(request, "metadata_json") and (meta := loads(request.metadata_json)):
        where.append("(cron.metadata @> %s)")
        params.append(jsonb(meta))
    return " AND ".join(where), params


class CronsServer(CronsServicer):
    async def Create(self, request, context):
        cid = uid(request, "cron_id") or new_uuid()
        payload = cron_payload_to_dict(request.payload)
        # The cron's id rides along in every run it spawns.
        cfg = payload.setdefault("config", {})
        cfg.setdefault("configurable", {})["cron_id"] = cid
        tz = opt(request, "timezone")
        try:
            nxt = next_run_date(request.schedule, tz)
        except Exception as e:
            await invalid(context, f"Invalid cron schedule '{request.schedule}': {e}")
        meta = loads(request.metadata_json) if opt(request, "metadata_json") else {}
        orc = "keep" if opt(request, "on_run_completed") == ecc.keep else "delete"
        row = await db.fetchrow(
            "INSERT INTO cron (cron_id,assistant_id,thread_id,user_id,schedule,payload,metadata,next_run_date,end_time,"
            f"on_run_completed,enabled,timezone) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {COLS}",
            (
                cid,
                payload.get("assistant_id"),
                uid(request, "thread_id"),
                opt(request, "user_id"),
                request.schedule,
                jsonb(payload),
                jsonb(meta),
                nxt,
                from_ts(request, "end_time"),
                orc,
                request.enabled if opt(request, "enabled") is not None else True,
                tz,
            ),
        )
        return cron_to_proto(row)

    async def Get(self, request, context):
        f, p = auth_filter_sql(request.filters)
        row = await db.fetchrow(
            f"SELECT {COLS} FROM cron WHERE cron_id = %s AND {f}",
            [request.cron_id.value, *p],
        )
        if row is None:
            await not_found(context, "cron", request.cron_id.value)
        return cron_to_proto(row)

    async def Patch(self, request, context):
        cid = request.cron_id.value
        f, p = auth_filter_sql(request.filters)
        async with db.tx() as c:
            cur = await db.fetchrow(
                f"SELECT schedule, timezone, payload, assistant_id FROM cron WHERE cron_id = %s AND {f} FOR UPDATE",
                [cid, *p],
                c=c,
            )
            if cur is None:
                await not_found(context, "cron", cid)
            schedule = opt(request, "schedule")
            tz = opt(request, "timezone")
            payload = {
                **(cur["payload"] or {}),
                **(cron_payload_to_dict(request.payload) if request.HasField("payload") else {}),
            }
            nxt = None
            if schedule or tz:
                try:
                    nxt = next_run_date(schedule or cur["schedule"], tz or cur["timezone"])
                except Exception as e:
                    await invalid(
                        context,
                        f"Invalid cron schedule '{schedule or cur['schedule']}': {e}",
                    )
            orc = None
            if opt(request, "on_run_completed") is not None:
                orc = "keep" if request.on_run_completed == ecc.keep else "delete"
            meta = loads(request.metadata_json) if opt(request, "metadata_json") else None
            row = await db.fetchrow(
                "UPDATE cron SET schedule = COALESCE(%s, schedule), next_run_date = COALESCE(%s, next_run_date), "
                "end_time = CASE WHEN %s THEN NULL ELSE COALESCE(%s, end_time) END, enabled = COALESCE(%s, enabled), "
                "on_run_completed = COALESCE(%s, on_run_completed), payload = %s, timezone = COALESCE(%s, timezone), "
                f"metadata = metadata || COALESCE(%s, '{{}}'::jsonb), updated_at = NOW() WHERE cron_id = %s RETURNING {COLS}",
                (
                    schedule,
                    nxt,
                    bool(opt(request, "clear_end_time")),
                    from_ts(request, "end_time"),
                    opt(request, "enabled"),
                    orc,
                    jsonb(payload),
                    tz,
                    jsonb(meta),
                    cid,
                ),
                c=c,
            )
        return cron_to_proto(row)

    async def Delete(self, request, context):
        f, p = auth_filter_sql(request.filters)
        if (
            await db.execute(
                f"DELETE FROM cron WHERE cron_id = %s AND {f}",
                [request.cron_id.value, *p],
            )
            == 0
        ):
            await not_found(context, "cron", request.cron_id.value)
        return Empty()

    async def Search(self, request, context):
        where, params = _where(request)
        col = _SORT.get(request.sort_by, "created_at") if opt(request, "sort_by") else "created_at"
        direction = "ASC" if opt(request, "sort_order") == pb.SortOrder.ASC else "DESC"
        rows = await db.fetch(
            "SELECT "
            + ", ".join("cron." + c.strip() for c in COLS.split(","))
            + f" FROM cron LEFT JOIN thread USING (thread_id) WHERE {where} ORDER BY cron.{col} {direction} LIMIT %s OFFSET %s",
            [*params, opt(request, "limit") or 10, opt(request, "offset") or 0],
        )
        return pb.SearchCronsResponse(crons=[cron_to_proto(r) for r in rows])

    async def Count(self, request, context):
        where, params = _where(request)
        row = await db.fetchrow(
            f"SELECT COUNT(*) AS n FROM cron LEFT JOIN thread USING (thread_id) WHERE {where}",
            params,
        )
        return pb.CountResponse(count=row["n"])

    async def Next(self, request, context):
        sql = (
            f"SELECT {COLS}, NOW() as now FROM cron WHERE (end_time IS NULL OR end_time >= NOW()) "
            "AND next_run_date <= NOW() AND enabled = TRUE ORDER BY next_run_date ASC"
        )
        params: list = []
        if request.limit > 0:
            sql += " LIMIT %s"
            params.append(request.limit)
        rows = await db.fetch(sql + " FOR NO KEY UPDATE SKIP LOCKED", params)
        return pb.NextCronsResponse(
            crons=[pb.CronWithNow(cron=cron_to_proto(r), now=ts(r["now"])) for r in rows],
        )

    async def SetNextRunDate(self, request, context):
        await db.execute(
            "UPDATE cron SET next_run_date = %s WHERE cron_id = %s",
            (from_ts(request, "next_run_date"), request.cron_id.value),
        )
        return Empty()
