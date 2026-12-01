"""Checkpointer service (Go: internal/servers `checkpointerServiceImpl`)."""

from __future__ import annotations

from google.protobuf.empty_pb2 import Empty

from server.core_server import checkpoint, db
from server.grpc_common.proto import checkpointer_pb2 as cpb
from server.grpc_common.proto import engine_common_pb2 as epb
from server.grpc_common.proto.checkpointer_pb2_grpc import CheckpointerServicer


class CheckpointerServer(CheckpointerServicer):
    async def Put(self, request, context):
        nxt = await checkpoint.put(request)
        return cpb.PutResponse(next_config=epb.EngineRunnableConfig(**nxt))

    async def PutWrites(self, request, context):
        await checkpoint.put_writes(request)
        return Empty()

    async def GetTuple(self, request, context):
        tup = await checkpoint.get_tuple(request)
        return (
            cpb.GetTupleResponse(checkpoint_tuple=tup)
            if tup is not None
            else cpb.GetTupleResponse()
        )

    async def List(self, request, context):
        return cpb.ListResponse(checkpoint_tuples=await checkpoint.list_tuples(request))

    async def GetDeltaChannelHistory(self, request, context):
        # DeltaChannel reconstruction: seed + chain writes per channel, walked
        # server-side in two queries (see checkpoint.py).
        return cpb.GetDeltaChannelHistoryResponse(
            entries=await checkpoint.get_delta_channel_history(request),
        )

    async def DeleteThread(self, request, context):
        await checkpoint.delete_for_threads([request.thread_id])
        return Empty()

    async def DeleteForRuns(self, request, context):
        async with db.tx() as c:
            await checkpoint.delete_for_runs(list(request.run_ids), c=c)
        return Empty()

    async def CopyThread(self, request, context):
        async with db.tx() as c:
            await checkpoint.copy_thread(request.from_thread_id, request.to_thread_id, c=c)
        return Empty()

    async def Prune(self, request, context):
        ids = list(request.thread_ids)
        if request.strategy == cpb.PruneRequest.PruneStrategy.DELETE_ALL:
            if request.sync_checkpoint_delete:
                await checkpoint.delete_for_threads(ids)
            else:
                await checkpoint.enqueue_thread_delete(ids)
        else:
            await checkpoint.prune_keep_latest(ids)
        return Empty()

    async def GetCapabilities(self, request, context):
        return cpb.Capabilities(
            supports_delete_thread=True,
            supports_prune=True,
            supports_delete_for_runs=True,
            supports_copy_thread=True,
        )
