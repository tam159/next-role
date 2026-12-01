"""Entry point: `python -m server.core_server` (Go: cmd/core-server/main.go).

Start order mirrors the Go binary: connect Postgres, connect Redis, apply the
schema, start background jobs, register the gRPC services, serve.
"""

from __future__ import annotations

import asyncio
import logging
import signal

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from server.core_server import __version__, background, config, db, migrations, rds
from server.core_server.servers.assistants import AssistantsServer
from server.core_server.servers.checkpointer import CheckpointerServer
from server.core_server.servers.crons import CronsServer
from server.core_server.servers.misc import AdminServer, CacheServer
from server.core_server.servers.runs import RunsServer
from server.core_server.servers.store import StoreServer
from server.core_server.servers.threads import ThreadsServer
from server.grpc_common.proto import checkpointer_pb2_grpc, core_api_pb2_grpc, store_pb2_grpc

logger = logging.getLogger("core_server")


class ErrorLogger(grpc.aio.ServerInterceptor):
    """Log unexpected handler exceptions with the method name (gRPC would only say UNKNOWN)."""

    async def intercept_service(self, continuation, handler_call_details):
        handler = await continuation(handler_call_details)
        if handler is None or handler.unary_unary is None:
            return handler
        method, inner = handler_call_details.method, handler.unary_unary

        async def wrapped(request, context):
            try:
                return await inner(request, context)
            except grpc.aio.AbortError, asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("RPC %s failed", method)
                await context.abort(grpc.StatusCode.INTERNAL, f"{type(exc).__name__}: {exc}")

        return grpc.unary_unary_rpc_method_handler(
            wrapped,
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )


async def serve() -> None:
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="time=%(asctime)s level=%(levelname)s logger=%(name)s msg=%(message)s",
    )
    logger.info("Starting core_server %s", __version__)
    logger.info("Connecting to Postgres")
    await db.open_pool()
    logger.info("Connecting to Redis")
    await rds.client().ping()
    await migrations.apply_postgres_schema()

    server = grpc.aio.server(
        interceptors=[ErrorLogger()],
        options=[
            ("grpc.max_receive_message_length", config.MAX_MSG_BYTES),
            ("grpc.max_send_message_length", config.MAX_MSG_BYTES),
            ("grpc.keepalive_permit_without_calls", 1),
            ("grpc.http2.min_recv_ping_interval_without_data_ms", 5000),
            ("grpc.http2.max_ping_strikes", 0),
        ],
    )
    core_api_pb2_grpc.add_AssistantsServicer_to_server(AssistantsServer(), server)
    core_api_pb2_grpc.add_ThreadsServicer_to_server(ThreadsServer(), server)
    core_api_pb2_grpc.add_RunsServicer_to_server(RunsServer(), server)
    core_api_pb2_grpc.add_CronsServicer_to_server(CronsServer(), server)
    core_api_pb2_grpc.add_CacheServicer_to_server(CacheServer(), server)
    core_api_pb2_grpc.add_AdminServicer_to_server(AdminServer(), server)
    checkpointer_pb2_grpc.add_CheckpointerServicer_to_server(CheckpointerServer(), server)
    store_pb2_grpc.add_StoreServicer_to_server(StoreServer(), server)
    hs = health.aio.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(hs, server)
    await hs.set("", health_pb2.HealthCheckResponse.SERVING)

    server.add_insecure_port(config.BIND)
    tasks = background.start()
    await server.start()
    logger.info("Core API server listening uri=%s", config.BIND)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    logger.info("Shutting down")
    for t in tasks:
        t.cancel()
    await server.stop(grace=5)
    await rds.close()
    await db.close_pool()


if __name__ == "__main__":
    asyncio.run(serve())
