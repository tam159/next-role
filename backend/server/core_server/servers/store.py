"""Store service (Go: storeServiceImpl + `postgresStore`).

New in 0.19: the long-term memory store (`store` table) is served by the core
over a single `Batch` RPC; the Python side is just `GrpcStore`.  Namespaces
are stored dot-joined in `store.prefix`.  Vector search is not reconstructed.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

import grpc
import meteorjson
from google.protobuf.empty_pb2 import Empty

from server.core_server import db
from server.core_server.convert import opt
from server.grpc_common.proto import store_pb2 as spb
from server.grpc_common.proto.store_pb2_grpc import StoreServicer

_TTL_EXPR = (
    "NOW() + CASE WHEN s.ttl_minutes_exact IS NOT NULL AND s.ttl_minutes_exact_at = s.updated_at "
    "THEN s.ttl_minutes_exact ELSE s.ttl_minutes END * interval '1 minute'"
)
_CMP = {
    spb.FILTER_OP_GT: ">",
    spb.FILTER_OP_GTE: ">=",
    spb.FILTER_OP_LT: "<",
    spb.FILTER_OP_LTE: "<=",
}


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ns_regex(cond) -> str:
    body = r"\.".join("[^.]+" if p == "*" else re.escape(p) for p in cond.path)
    if cond.match_type == spb.MATCH_TYPE_SUFFIX:
        return rf"(^|\.){body}$"
    return rf"^{body}(\.|$)"


async def _put(c, op, now: datetime) -> None:
    prefix = ".".join(op.namespace)
    if not op.value_json:
        await db.execute("DELETE FROM store WHERE prefix = %s AND key = %s", (prefix, op.key), c=c)
        return
    exact = opt(op, "ttlMinutesExact")
    minutes = opt(op, "ttlMinutes")
    if exact is None and minutes is not None:
        exact = float(minutes)
    if minutes is None and exact is not None:
        minutes = math.ceil(exact)
    await db.execute(
        "INSERT INTO store (prefix, key, value, created_at, updated_at, expires_at, ttl_minutes, ttl_minutes_exact, ttl_minutes_exact_at) "
        "VALUES (%(p)s, %(k)s, %(v)s::jsonb, %(now)s, %(now)s, "
        "CASE WHEN %(exact)s::float8 > 0 THEN NOW() + %(exact)s::float8 * interval '1 minute' END, "
        "%(min)s, %(exact)s, CASE WHEN %(exact)s::float8 IS NOT NULL THEN %(now)s::timestamp END) "
        "ON CONFLICT (prefix, key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at, "
        "expires_at = EXCLUDED.expires_at, ttl_minutes = EXCLUDED.ttl_minutes, "
        "ttl_minutes_exact = EXCLUDED.ttl_minutes_exact, ttl_minutes_exact_at = EXCLUDED.ttl_minutes_exact_at",
        {
            "p": prefix,
            "k": op.key,
            "v": bytes(op.value_json).decode(),
            "now": now,
            "exact": exact,
            "min": minutes,
        },
        c=c,
    )


async def _get(c, op) -> spb.OpResult:
    prefix = ".".join(op.namespace)
    if op.refreshTTL:
        await db.execute(
            f"UPDATE store s SET expires_at = {_TTL_EXPR} WHERE s.prefix = %s AND s.key = %s AND s.ttl_minutes IS NOT NULL",
            (prefix, op.key),
            c=c,
        )
    row = await db.fetchrow(
        "SELECT key, value, created_at, updated_at FROM store WHERE prefix = %s AND key = %s",
        (prefix, op.key),
        c=c,
    )
    if row is None:
        return spb.OpResult(none=Empty())
    return spb.OpResult(
        item=spb.Item(
            namespace=list(op.namespace),
            key=row["key"],
            value_json=meteorjson.dumps(row["value"]),
            created_at=_iso(row["created_at"]),
            updated_at=_iso(row["updated_at"]),
        ),
    )


async def _search(c, op) -> spb.OpResult:
    prefix = ".".join(op.namespace_prefix)
    where, params = [], []
    if prefix:
        where.append("(store.prefix = %s OR store.prefix LIKE %s ESCAPE '\\')")
        params += [prefix, _like(prefix) + ".%"]
    for f in op.filter:
        if f.op in _CMP:  # range ops compare the text form, like the reference server
            operand = f.operand
            try:
                decoded = meteorjson.loads(operand)
                operand = decoded if isinstance(decoded, str) else operand
            except meteorjson.JSONDecodeError:
                pass
            where.append(f"value->>%s {_CMP[f.op]} %s")
            params += [f.key, operand]
        else:
            where.append(f"value->%s {'!=' if f.op == spb.FILTER_OP_NE else '='} %s::jsonb")
            params += [f.key, f.operand]
    sql = (
        "SELECT store.prefix, store.key, store.value, store.created_at, store.updated_at FROM store"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY store.updated_at DESC LIMIT %s OFFSET %s"
    )
    rows = await db.fetch(sql, [*params, op.limit or 10, op.offset or 0], c=c)
    if op.refreshTTL and rows:
        await db.execute(
            f"UPDATE store s SET expires_at = {_TTL_EXPR} WHERE s.ttl_minutes IS NOT NULL AND (s.prefix, s.key) IN "
            "(SELECT * FROM unnest(%s::text[], %s::text[]))",
            ([r["prefix"] for r in rows], [r["key"] for r in rows]),
            c=c,
        )
    return spb.OpResult(
        search=spb.SearchResult(
            items=[
                spb.SearchItem(
                    namespace=r["prefix"].split("."),
                    key=r["key"],
                    value_json=meteorjson.dumps(r["value"]),
                    created_at=_iso(r["created_at"]),
                    updated_at=_iso(r["updated_at"]),
                )
                for r in rows
            ],
        ),
    )


async def _list_namespaces(c, op) -> spb.OpResult:
    where, params = [], []
    for cond in op.match_conditions:
        where.append("prefix ~ %s")
        params.append(_ns_regex(cond))
    depth = opt(op, "max_depth") or None
    rows = await db.fetch(
        "SELECT DISTINCT truncated_prefix FROM (SELECT CASE WHEN %s::integer IS NOT NULL THEN "
        "array_to_string((string_to_array(prefix, '.'))[1:%s::integer], '.') ELSE prefix END AS truncated_prefix FROM store"
        + (" WHERE " + " AND ".join(where) if where else "")
        + ") AS sub ORDER BY truncated_prefix LIMIT %s OFFSET %s",
        [depth, depth, *params, op.limit or 100, op.offset or 0],
        c=c,
    )
    return spb.OpResult(
        list_namespaces=spb.ListNamespacesResult(
            namespaces=[spb.Namespace(parts=r["truncated_prefix"].split(".")) for r in rows],
        ),
    )


class StoreServer(StoreServicer):
    async def Batch(self, request, context):
        ops = [(op.WhichOneof("op"), op) for op in request.ops]
        results = [spb.OpResult(none=Empty()) for _ in ops]
        now = datetime.now(timezone.utc).replace(tzinfo=None)  # one write timestamp per batch
        async with db.tx() as c:
            for i, (kind, op) in enumerate(ops):  # pass 1: reads
                if kind == "get":
                    results[i] = await _get(c, op.get)
                elif kind == "search":
                    if opt(op.search, "vector") is not None:
                        await context.abort(
                            grpc.StatusCode.UNIMPLEMENTED,
                            "vector search is not implemented by core_server",
                        )
                    results[i] = await _search(c, op.search)
                elif kind == "list_namespaces":
                    results[i] = await _list_namespaces(c, op.list_namespaces)
            for kind, op in ops:  # pass 2: writes
                if kind == "put":
                    if op.put.vectors:
                        await context.abort(
                            grpc.StatusCode.UNIMPLEMENTED,
                            "vector indexing is not implemented by core_server",
                        )
                    await _put(c, op.put, now)
                elif kind == "delete":
                    await db.execute(
                        "DELETE FROM store WHERE prefix = %s AND key = %s",
                        (".".join(op.delete.namespace), op.delete.key),
                        c=c,
                    )
        return spb.BatchResponse(results=results)
