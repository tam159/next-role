"""Cache and Admin services (Go: cacheServerImpl, adminServerImpl)."""

from __future__ import annotations

import grpc
from google.protobuf.empty_pb2 import Empty

from server.core_server import config, db, rds
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto.core_api_pb2_grpc import AdminServicer, CacheServicer


class CacheServer(CacheServicer):
    """Small Redis-backed KV with TTL the API uses for cross-replica caching."""

    async def Get(self, request, context):
        value = await rds.client().get(rds.keys.cache(request.key))
        return pb.CacheGetResponse(value=value) if value is not None else pb.CacheGetResponse()

    async def Set(self, request, context):
        ttl_ms = (
            request.ttl.seconds * 1000 + request.ttl.nanos // 1_000_000
            if request.HasField("ttl")
            else 0
        )
        await rds.client().set(rds.keys.cache(request.key), request.value, px=ttl_ms or None)
        return Empty()


class AdminServer(AdminServicer):
    """Test helper: wipe tables between test cases."""

    async def Truncate(self, request, context):
        if not config.ENABLE_ADMIN_APIS:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "admin APIs are disabled")
        async with db.tx() as c:
            if request.runs:
                await db.execute("DELETE FROM run", c=c)
                await db.execute("DELETE FROM run_heartbeat", c=c)
            if request.threads:
                await db.execute("DELETE FROM thread", c=c)
            if request.assistants:
                await db.execute(
                    "DELETE FROM assistant WHERE metadata->>'created_by' IS DISTINCT FROM 'system'",
                    c=c,
                )
            if request.checkpointer:
                await db.execute(
                    "TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_delete_queue",
                    c=c,
                )
            if request.store:
                await db.execute("DELETE FROM store", c=c)
        if request.runs:
            await rds.client().delete(rds.keys.queue_threads(), rds.keys.queue_wake())
        return Empty()
