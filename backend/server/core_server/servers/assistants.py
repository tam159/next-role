"""Assistants service (Go: assistantsServerImpl + assistantsRepoImpl).

Every Patch writes a new `assistant_versions` row and repoints `assistant` at
it; SetLatest copies an old version back onto the `assistant` row.
"""

from __future__ import annotations

from datetime import datetime, timezone

import grpc

from server.core_server import db
from server.core_server.convert import (
    assistant_to_proto,
    assistant_version_to_proto,
    auth_filter_sql,
    config_dict,
    jsonb,
    loads,
    new_uuid,
    not_found,
    opt,
)
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto.core_api_pb2_grpc import AssistantsServicer

COLS = "assistant_id, graph_id, version, updated_at, created_at, config, context, metadata, name, description"
VCOLS = "av.assistant_id, av.version, av.graph_id, av.config, av.metadata, av.created_at, av.name, av.description, av.context"
_SORT = {
    pb.AssistantsSortBy.ASSISTANT_ID: "assistant_id",
    pb.AssistantsSortBy.GRAPH_ID: "graph_id",
    pb.AssistantsSortBy.NAME: "name",
    pb.AssistantsSortBy.CREATED_AT: "created_at",
    pb.AssistantsSortBy.UPDATED_AT: "updated_at",
}
_SELECTABLE = {
    "assistant_id",
    "graph_id",
    "version",
    "updated_at",
    "created_at",
    "config",
    "context",
    "metadata",
    "name",
    "description",
}
_ALWAYS = ("assistant_id", "graph_id", "version", "updated_at", "created_at")


def _where(request) -> tuple[str, list]:
    sql, params = auth_filter_sql(request.filters)
    where = [sql]
    if opt(request, "graph_id"):
        where.append("graph_id = %s")
        params.append(request.graph_id)
    where.append("graph_id = ANY(%s)")
    params.append(list(request.graph_id_allowlist))
    if opt(request, "metadata_json"):
        meta = loads(request.metadata_json)
        if meta:
            where.append("(metadata @> %s)")
            params.append(jsonb(meta))
    if opt(request, "name"):
        where.append("name ILIKE %s")
        params.append(f"%{request.name}%")
    return " AND ".join(where), params


class AssistantsServer(AssistantsServicer):
    async def Get(self, request, context):
        f, p = auth_filter_sql(request.filters)
        row = await db.fetchrow(
            f"SELECT {COLS} FROM assistant WHERE assistant_id = %s AND {f}",
            [request.assistant_id, *p],
        )
        if row is None:
            await not_found(context, "assistant", request.assistant_id)
        return assistant_to_proto(row)

    async def Create(self, request, context):
        aid = request.assistant_id or new_uuid()
        config = config_dict(request) or {}
        ctx = loads(request.context_json) if opt(request, "context_json") else None
        meta = loads(request.metadata_json) if opt(request, "metadata_json") else {}
        async with db.tx() as c:
            existing = await db.fetchrow(
                f"SELECT {COLS} FROM assistant WHERE assistant_id = %s",
                (aid,),
                c=c,
            )
            if existing is not None:
                if request.if_exists == pb.OnConflictBehavior.DO_NOTHING:
                    return assistant_to_proto(existing)
                await context.abort(
                    grpc.StatusCode.ALREADY_EXISTS,
                    f"conflict: assistant {aid} already exists",
                )
            args = (
                aid,
                request.graph_id,
                jsonb(config),
                jsonb(ctx),
                jsonb(meta),
                opt(request, "name"),
                opt(request, "description"),
            )
            row = await db.fetchrow(
                "INSERT INTO assistant (assistant_id,graph_id,config,context,metadata,name,description) "
                f"VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {COLS}",
                args,
                c=c,
            )
            await db.execute(
                "INSERT INTO assistant_versions (assistant_id,graph_id,config,context,metadata,version,name,description) "
                "VALUES (%s,%s,%s,%s,%s,1,%s,%s)",
                args,
                c=c,
            )
        return assistant_to_proto(row)

    async def Patch(self, request, context):
        f, p = auth_filter_sql(request.filters)
        async with db.tx() as c:
            cur = await db.fetchrow(
                "SELECT assistant_id, graph_id, config, context, metadata, name, description FROM assistant "
                f"WHERE assistant_id = %s AND {f} FOR UPDATE",
                [request.assistant_id, *p],
                c=c,
            )
            if cur is None:
                await not_found(context, "assistant", request.assistant_id)
            top = await db.fetchrow(
                "SELECT COALESCE(MAX(version), 0) AS v FROM assistant_versions WHERE assistant_id = %s",
                (request.assistant_id,),
                c=c,
            )
            version = top["v"] + 1
            new = {
                "graph_id": opt(request, "graph_id") or cur["graph_id"],
                "config": config_dict(request) if request.HasField("config") else cur["config"],
                "context": loads(request.context_json)
                if opt(request, "context_json")
                else cur["context"],
                "metadata": {
                    **(cur["metadata"] or {}),
                    **(loads(request.metadata_json) if opt(request, "metadata_json") else {}),
                },
                "name": opt(request, "name") or cur["name"],
                "description": opt(request, "description")
                if opt(request, "description") is not None
                else cur["description"],
            }
            await db.execute(
                "INSERT INTO assistant_versions (assistant_id,graph_id,config,context,metadata,version,name,description) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    request.assistant_id,
                    new["graph_id"],
                    jsonb(new["config"] or {}),
                    jsonb(new["context"]),
                    jsonb(new["metadata"]),
                    version,
                    new["name"],
                    new["description"],
                ),
                c=c,
            )
            row = await db.fetchrow(
                "UPDATE assistant SET version = %s, updated_at = %s, graph_id = %s, config = %s, context = %s, "
                f"name = %s, description = %s, metadata = %s WHERE assistant_id = %s RETURNING {COLS}",
                (
                    version,
                    datetime.now(timezone.utc),
                    new["graph_id"],
                    jsonb(new["config"] or {}),
                    jsonb(new["context"]),
                    new["name"],
                    new["description"],
                    jsonb(new["metadata"]),
                    request.assistant_id,
                ),
                c=c,
            )
        return assistant_to_proto(row)

    async def Delete(self, request, context):
        from server.core_server.servers.runs import cancel_runs

        f, p = auth_filter_sql(request.filters)
        aid = request.assistant_id
        n = await db.execute(f"DELETE FROM assistant WHERE assistant_id = %s AND {f}", [aid, *p])
        if n == 0:
            await not_found(context, "assistant", aid)
        inflight = await db.fetch(
            "SELECT run_id, thread_id, status FROM run WHERE assistant_id = %s AND status IN ('pending','running')",
            (aid,),
        )
        if inflight:
            await cancel_runs(inflight, "rollback", f"assistant {aid} deleted")
        if request.delete_threads:
            from server.core_server.servers.threads import delete_threads

            rows = await db.fetch(
                "SELECT thread_id FROM thread WHERE metadata->>'assistant_id' = %s",
                (aid,),
            )
            await delete_threads([r["thread_id"] for r in rows])
        return pb.DeleteAssistantsResponse(assistant_ids=[aid])

    async def Search(self, request, context):
        where, params = _where(request)
        col = (
            _SORT.get(request.sort_by, "created_at")
            if opt(request, "sort_by") is not None
            else "created_at"
        )
        direction = "asc" if opt(request, "sort_order") == pb.SortOrder.ASC else "desc"
        sel = [s for s in request.select if s in _SELECTABLE]
        cols = ", ".join(dict.fromkeys([*sel, *_ALWAYS])) if sel else COLS
        limit = opt(request, "limit") or 10
        offset = opt(request, "offset") or 0
        rows = await db.fetch(
            f"SELECT {cols} FROM assistant WHERE {where} ORDER BY {col} {direction} LIMIT %s OFFSET %s",
            [*params, limit, offset],
        )
        return pb.SearchAssistantsResponse(assistants=[assistant_to_proto(r) for r in rows])

    async def Count(self, request, context):
        where, params = _where(request)
        row = await db.fetchrow(f"SELECT COUNT(*) AS n FROM assistant WHERE {where}", params)
        return pb.CountResponse(count=row["n"])

    async def GetVersions(self, request, context):
        f, p = auth_filter_sql(request.filters, "assistant.metadata")
        where, params = ["assistant_id = %s", f], [request.assistant_id, *p]
        if opt(request, "metadata_json") and (meta := loads(request.metadata_json)):
            where.append("(av.metadata @> %s)")
            params.append(jsonb(meta))
        rows = await db.fetch(
            f"SELECT {VCOLS} FROM assistant_versions AS av JOIN assistant USING (assistant_id) "
            f"WHERE {' AND '.join(where)} ORDER BY av.version DESC LIMIT %s OFFSET %s",
            [*params, opt(request, "limit") or 10, opt(request, "offset") or 0],
        )
        return pb.GetAssistantVersionsResponse(
            versions=[assistant_version_to_proto(r) for r in rows],
        )

    async def SetLatest(self, request, context):
        f, p = auth_filter_sql(request.filters, "assistant.metadata")
        async with db.tx() as c:
            v = await db.fetchrow(
                f"SELECT {VCOLS} FROM assistant_versions AS av JOIN assistant USING (assistant_id) "
                f"WHERE av.assistant_id = %s AND av.version = %s AND {f}",
                [request.assistant_id, request.version, *p],
                c=c,
            )
            if v is None:
                await not_found(
                    context,
                    "assistant",
                    f"{request.assistant_id} version {request.version}",
                )
            row = await db.fetchrow(
                "UPDATE assistant SET config = %s, context = %s, metadata = %s, version = %s, name = %s, description = %s "
                f"WHERE assistant_id = %s RETURNING {COLS}",
                (
                    jsonb(v["config"]),
                    jsonb(v["context"]),
                    jsonb(v["metadata"]),
                    v["version"],
                    v["name"],
                    v["description"],
                    request.assistant_id,
                ),
                c=c,
            )
        return assistant_to_proto(row)
