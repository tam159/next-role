import os

if not (
    (disable_truststore := os.getenv("DISABLE_TRUSTSTORE")) and disable_truststore.lower() == "true"
):
    import truststore

    truststore.inject_into_ssl()

import asyncio
import functools
import json
import logging.config
import pathlib
import signal
import socket
from contextlib import suppress

import structlog

from server.api.asyncio import NoSignalServer, run_main_loop
from server.api.go_prometheus_metrics import merge_go_prometheus_text
from server.api.runtime import lifespan
from server.api.runtime.metrics import get_metrics
from server.api.utils.errors import GraphLoadError, HealthServerStartupError
from server.api.utils.network import format_hostport, normalize_host
from server.runtime.database import healthcheck

logger = structlog.stdlib.get_logger(__name__)

health_server_task: asyncio.Task | None = None
shutdown_reason: str | None = None


def _ensure_port_available(host: str, port: int) -> None:
    host = normalize_host(host)
    # Pin AF_INET6 for IPv6 literals: glibc's getaddrinfo can return EAI_ADDRFAMILY
    # on IPv6-only hosts when the family is unspecified.
    family = socket.AF_INET6 if ":" in host else socket.AF_UNSPEC
    lookup_host = None if host == "" else host
    last_error: OSError | None = None
    try:
        addrinfos = socket.getaddrinfo(
            lookup_host,
            port,
            family=family,
            type=socket.SOCK_STREAM,
            flags=socket.AI_PASSIVE,
        )
    except OSError as exc:
        raise HealthServerStartupError(host, port, exc) from exc

    for family, socktype, proto, _, sockaddr in addrinfos:
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(sockaddr)
                return
        except OSError as exc:
            last_error = exc

    if last_error is None:
        last_error = OSError(f"Could not resolve bind address for host {host!r}")
    raise HealthServerStartupError(host, port, last_error)


async def health_and_metrics_server():
    import uvicorn  # noqa: PLC0415
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest  # noqa: PLC0415
    from starlette.applications import Starlette  # noqa: PLC0415
    from starlette.requests import Request  # noqa: PLC0415
    from starlette.responses import JSONResponse, PlainTextResponse  # noqa: PLC0415
    from starlette.routing import Mount, Route  # noqa: PLC0415

    from server.api import config as lc_config  # noqa: PLC0415
    from server.api.api.meta import METRICS_FORMATS, meta_pool_stats  # noqa: PLC0415

    port = int(os.getenv("PORT", "8080"))
    # Empty means every interface: asyncio then opens one socket per address
    # family, so the server answers on IPv4 and IPv6.
    host = normalize_host(os.getenv("LANGGRAPH_SERVER_HOST", ""))

    async def health_endpoint(request: Request):
        check_db = int(request.query_params.get("check_db", "1"))

        await healthcheck(check_db=bool(check_db))
        return JSONResponse({"status": "ok"})

    async def metrics_endpoint(request: Request):
        metrics_format = request.query_params.get("format", "prometheus")
        if metrics_format not in METRICS_FORMATS:
            await logger.awarning(
                f"metrics format {metrics_format} not supported, falling back to prometheus",
            )
            metrics_format = "prometheus"

        if metrics_format == "prometheus":
            # Served from THIS process's OTLP Prometheus registry. The collector
            # runs in every process, so this queue worker exposes its worker
            # gauges and its own pool stats — but NOT queue depth
            # (num_pending/num_running), which the collector emits on the API
            # process only. Mirrors the main API /metrics (api/meta.py:meta_metrics).
            # In multi-process, Go owns workers + queue depth; merge that registry
            # via Runs.PrometheusMetrics gRPC so scrapers still only hit this path.
            body = await merge_go_prometheus_text(generate_latest())
            return PlainTextResponse(body, media_type=CONTENT_TYPE_LATEST)

        # JSON: hand-built snapshot of workers + pool stats.
        worker_metrics = get_metrics()["workers"]
        pg_redis_stats = await meta_pool_stats()
        return JSONResponse({**pg_redis_stats, "workers": worker_metrics})

    routes = [
        Route("/ok", health_endpoint),
        Route("/metrics", metrics_endpoint),
    ]
    app = Starlette(routes=routes)
    if lc_config.MOUNT_PREFIX:
        app = Starlette(
            routes=[*routes, Mount(lc_config.MOUNT_PREFIX, app=app)],
            lifespan=app.router.lifespan_context,
            exception_handlers=app.exception_handlers,
        )

    try:
        _ensure_port_available(host, port)
    except HealthServerStartupError as exc:
        await logger.aerror(
            str(exc),
            host=exc.host,
            port=exc.port,
            cause=str(exc.cause),
        )
        raise

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="error",
        access_log=False,
    )
    # Server will run indefinitely until the process is terminated
    server = NoSignalServer(config)

    logger.info(
        f"Health and metrics server started at http://{format_hostport(host, port)}",
    )
    try:
        await server.serve()
    except SystemExit as exc:
        if exc.code == 0:
            return
        try:
            _ensure_port_available(host, port)
        except HealthServerStartupError as port_exc:
            await logger.aerror(
                str(port_exc),
                host=port_exc.host,
                port=port_exc.port,
                cause=str(port_exc.cause),
            )
            raise port_exc from None
        error = HealthServerStartupError(host, port, exc)
        await logger.aerror(
            str(error),
            host=error.host,
            port=error.port,
            cause=str(error.cause),
        )
        raise error from None
    except OSError as exc:
        error = HealthServerStartupError(host, port, exc)
        await logger.aerror(
            str(error),
            host=error.host,
            port=error.port,
            cause=str(error.cause),
        )
        raise error from exc
    except asyncio.CancelledError:
        logger.info("Shutting down health and metrics server")


async def entrypoint(
    entrypoint_name: str = "python-queue",
    cancel_event: asyncio.Event | None = None,
):
    from server.api import logging as lg_logging  # noqa: PLC0415
    from server.api import timing  # noqa: PLC0415
    from server.api.api import custom_app_lifespan  # noqa: PLC0415
    from server.api.server import app  # noqa: PLC0415

    lg_logging.set_logging_context({"entrypoint": entrypoint_name})
    tasks: set[asyncio.Task] = set()
    wrapped_lifespan = timing.combine_lifespans(
        functools.partial(
            lifespan.lifespan,
            with_cron_scheduler=False,
            taskset=tasks,
            cancel_event=cancel_event,
        ),
        custom_app_lifespan,
    )

    async with wrapped_lifespan(app):
        # Create the health server task once all start up operations are complete and the API is ready to serve traffic
        global health_server_task
        health_server_task = asyncio.create_task(health_and_metrics_server())

        # If the health server fails unexpectedly, trigger shutdown
        def _on_health_server_done(task: asyncio.Task) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None and cancel_event is not None:
                logger.error(
                    "Health server failed unexpectedly, triggering shutdown",
                    error=str(exc),
                )
                global shutdown_reason
                shutdown_reason = f"health server failed: {exc}"
                cancel_event.set()

        health_server_task.add_done_callback(_on_health_server_done)

        # Keep everything running until it's time to shutdown
        # The only way we want to be able to exit this loop is through a cancelled error
        while True:
            await asyncio.sleep(3600)


async def main(entrypoint_name: str = "python-queue"):
    """Run the queue entrypoint and shut down gracefully on SIGTERM/SIGINT."""

    loop = asyncio.get_running_loop()
    cancel_event = asyncio.Event()

    # Attach signal handler for SIGTERM
    def _handle_signal() -> None:
        global shutdown_reason
        if not cancel_event.is_set():
            shutdown_reason = "sigterm signal received"
            cancel_event.set()

    try:
        loop.add_signal_handler(signal.SIGTERM, _handle_signal)
    except NotImplementedError, RuntimeError:
        signal.signal(signal.SIGTERM, lambda *_: _handle_signal())

    # Start the queue entrypoint
    entry_task = asyncio.create_task(
        entrypoint(
            entrypoint_name=entrypoint_name,
            cancel_event=cancel_event,
        ),
    )

    # Handle the case where the entrypoint errors out
    def _on_entry_task_done(task: asyncio.Task) -> None:
        global shutdown_reason
        logger.info("Entrypoint task finished")
        if not cancel_event.is_set():
            shutdown_reason = "entrypoint task finished"
            cancel_event.set()

    entry_task.add_done_callback(_on_entry_task_done)

    # Wait for something to trigger shutdown
    await cancel_event.wait()
    from server.api.timing.startup import shutdown_log_fields  # noqa: PLC0415

    shutdown_fields = shutdown_log_fields()
    log_shutdown = (
        logger.warning if not shutdown_fields.get("startup_complete", True) else logger.info
    )
    log_shutdown(
        "Shutting down queue...",
        shutdown_reason=shutdown_reason,
        **shutdown_fields,
    )

    # Wait for the queue entrypoint to finish
    entry_task.cancel()
    try:
        await entry_task
    except asyncio.CancelledError:
        pass
    except (GraphLoadError, HealthServerStartupError) as exc:
        raise SystemExit(1) from exc
    except RuntimeError as exc:
        if str(exc) == "generator didn't yield":
            last_error = lifespan.get_last_error()
            if last_error is not None:
                logger.exception(
                    "Application startup failed",
                    error_type=type(last_error).__name__,
                    error_message=str(last_error),
                )
                raise SystemExit(1) from None
        raise
    except Exception as exc:
        logger.exception("Queue entrypoint task failed", exc_info=exc)
        raise SystemExit(1) from exc

    # Shutdown the health and metrics server
    global health_server_task
    if health_server_task is not None:
        health_server_task.cancel()
        # We suppress everything here as errors with the health server before cancellation have already been handled
        with suppress(asyncio.CancelledError, Exception):
            await health_server_task
        logger.info("Health and metrics server finished")


if __name__ == "__main__":
    # Set before any server.api.api import. That package's __init__ pulls in
    # auth.middleware, which builds the auth backend at import time. Custom JS
    # auth then imports js.remote and freezes REMOTE_PORT from this flag; if we
    # set it too late the colocated queue worker binds 5555 instead of 5565.
    from server.api import config

    config.IS_QUEUE_ENTRYPOINT = True

    with open(pathlib.Path(__file__).parent.parent / "logging.json") as file:
        loaded_config = json.load(file)
        logging.config.dictConfig(loaded_config)
    run_main_loop(main())
