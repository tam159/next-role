import asyncio
import functools
import importlib
import importlib.util
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import structlog
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Route

from server.api import timing
from server.api.api.a2a import a2a_routes
from server.api.api.assistants import assistants_routes
from server.api.api.event_streaming import event_streaming_routes
from server.api.api.mcp import mcp_routes
from server.api.api.meta import meta_info, meta_metrics
from server.api.api.openapi import get_openapi_spec
from server.api.api.profile import profile_routes
from server.api.api.runs import runs_routes
from server.api.api.store import store_routes
from server.api.api.threads import threads_routes
from server.api.api.ui import ui_routes
from server.api.auth.middleware import auth_middleware
from server.api.config import (
    A2A_ENABLED,
    FF_PYSPY_PROFILING_ENABLED,
    HTTP_CONFIG,
    LANGGRAPH_ENCRYPTION,
    MCP_ENABLED,
    MIGRATIONS_PATH,
    RUNS_ENABLED,
    THREADS_ENABLED,
)
from server.api.feature_flags import (
    FF_V2_EVENT_STREAMING,
    IS_POSTGRES_OR_GRPC_BACKEND,
)
from server.api.graph import js_bg_tasks
from server.api.grpc.client import get_shared_client
from server.api.js.base import is_js_path
from server.api.timing import profiled_import
from server.api.validation import render_docs_html
from server.runtime import database as runtime_database
from server.runtime.database import healthcheck
from server.runtime.retry import OVERLOADED_EXCEPTIONS

HEALTHCHECK_TIMEOUT_SECONDS = 3.0

if TYPE_CHECKING:
    from server.api.schema import ServiceHealth

logger = structlog.stdlib.get_logger(__name__)


async def grpc_healthcheck():
    """Check the health of the gRPC server."""
    try:
        client = await get_shared_client()
        await client.healthcheck()
    except Exception as exc:
        logger.warning(
            "gRPC health check failed. Either the gRPC server is not running or is not responding.",
            error=exc,
        )
        raise HTTPException(
            status_code=500,
            detail="gRPC health check failed. Either the gRPC server is not running or is not responding.",
        ) from exc


def _data_dependency_checks() -> dict[str, Callable[[], Awaitable[None]]]:
    """Per-dependency probes, or the combined `healthcheck` as a fallback.

    Both in-repo runtimes provide `dependency_checks`. `langgraph_runtime`
    resolves its backend from LANGGRAPH_RUNTIME_EDITION at import time, and an
    out-of-tree edition (`community`) is not pinned here, so it may not.
    """
    checks = getattr(runtime_database, "dependency_checks", None)
    if checks is None:
        return {"database": healthcheck}
    return checks()


async def ok(request: Request, *, disabled: bool = False):
    if disabled:
        # We still expose an /ok endpoint even if disable_meta is set so that
        # the operator knows the server started up.
        return JSONResponse({"ok": True})
    check_db = int(request.query_params.get("check_db", "0"))  # must be "0" or "1"

    checks: dict[str, Callable[[], Awaitable[None]]] = {}
    services: dict[str, ServiceHealth] = {}

    data_checks = _data_dependency_checks()
    if check_db:
        checks.update(data_checks)
    else:
        services.update(dict.fromkeys(data_checks, "skipped"))

    if js_bg_tasks:
        from server.api.js.remote import js_healthcheck  # noqa: PLC0415

        checks["js_runtime"] = js_healthcheck

    # Check `core-api` server health
    if IS_POSTGRES_OR_GRPC_BACKEND:
        checks["core_api"] = grpc_healthcheck

    results = await asyncio.gather(
        *(
            asyncio.wait_for(check(), timeout=HEALTHCHECK_TIMEOUT_SECONDS)
            for check in checks.values()
        ),
        return_exceptions=True,
    )

    failed = False
    for name, result in zip(checks, results, strict=True):
        if isinstance(result, BaseException):
            failed = True
            services[name] = "unhealthy"
            logger.warning("Healthcheck failed", service=name, exc_info=result)
        else:
            services[name] = "healthy"

    overloaded = any(isinstance(result, OVERLOADED_EXCEPTIONS) for result in results)
    return JSONResponse(
        {"ok": not failed, "services": services},
        status_code=503 if overloaded else 500 if failed else 200,
    )


async def openapi(request: Request):
    spec = await asyncio.to_thread(get_openapi_spec)
    return Response(spec, media_type="application/json")


async def docs(request: Request):
    spec = await asyncio.to_thread(get_openapi_spec)
    return HTMLResponse(render_docs_html(spec))


shadowable_meta_routes: list[BaseRoute] = [
    Route("/", ok, methods=["GET"]),  # Root health check for load balancers
    Route("/info", meta_info, methods=["GET"]),
]
unshadowable_meta_routes: list[BaseRoute] = [
    Route("/ok", ok, methods=["GET"]),
    Route("/metrics", meta_metrics, methods=["GET"]),
    Route("/docs", docs, methods=["GET"]),
    Route("/openapi.json", openapi, methods=["GET"]),
]

middleware_for_protected_routes = [auth_middleware]

# Add encryption context middleware if encryption is configured
if LANGGRAPH_ENCRYPTION:
    from server.api.encryption.context import EncryptionContextMiddleware

    middleware_for_protected_routes.append(Middleware(EncryptionContextMiddleware))

protected_routes: list[BaseRoute] = []

if HTTP_CONFIG:
    if not HTTP_CONFIG.get("disable_assistants"):
        protected_routes.extend(assistants_routes)
    if RUNS_ENABLED:
        protected_routes.extend(runs_routes)
    if THREADS_ENABLED:
        protected_routes.extend(threads_routes)
    if not HTTP_CONFIG.get("disable_store"):
        protected_routes.extend(store_routes)
    if FF_PYSPY_PROFILING_ENABLED:
        protected_routes.extend(profile_routes)
    if not HTTP_CONFIG.get("disable_ui"):
        protected_routes.extend(ui_routes)
    if MCP_ENABLED:
        protected_routes.extend(mcp_routes)
    if A2A_ENABLED:
        protected_routes.extend(a2a_routes)
    # disable_runs also unmounts event streaming: its WebSocket and the
    # /runs/{run_id}/protocol route can start, cancel and attach runs, so leaving
    # them mounted would let clients create runs on a deployment that disabled runs.
    if FF_V2_EVENT_STREAMING and RUNS_ENABLED and not HTTP_CONFIG.get("disable_event_streaming"):
        protected_routes.extend(event_streaming_routes)
else:
    protected_routes.extend(assistants_routes)
    protected_routes.extend(runs_routes)
    protected_routes.extend(threads_routes)
    protected_routes.extend(store_routes)
    if FF_PYSPY_PROFILING_ENABLED:
        protected_routes.extend(profile_routes)
    protected_routes.extend(ui_routes)
    protected_routes.extend(mcp_routes)
    protected_routes.extend(a2a_routes)
    if FF_V2_EVENT_STREAMING:
        protected_routes.extend(event_streaming_routes)


def _metadata_fn(app_import: str) -> dict[str, str]:
    return {"app": app_import}


@timing.timer(
    message="Loaded custom app from {app}",
    metadata_fn=_metadata_fn,
    warn_threshold_secs=3,
    warn_message=(
        "Import for custom app {app} exceeded the expected startup time. "
        "Slow initialization (often due to work executed at import time) can delay readiness, "
        "slow scale-out velocity, and may cause deployments to be marked unhealthy."
    ),
    error_threshold_secs=30,
)
def load_custom_app(app_import: str) -> Starlette | None:
    # Expect a string in either "path/to/file.py:my_variable" or "some.module.in:my_variable"
    path, name = app_import.rsplit(":", 1)

    # skip loading custom app if it's a js path
    # we are handling this in `server.api.js.remote.JSCustomHTTPProxyMiddleware`
    if is_js_path(path):
        return None

    try:
        os.environ["__LANGGRAPH_DEFER_LOOPBACK_TRANSPORT"] = "true"
        with profiled_import(app_import):
            if os.path.isfile(path) or path.endswith(".py"):
                # Import from file path using a unique module name.
                spec = importlib.util.spec_from_file_location(
                    "user_router_module",
                    path,
                )
                if spec is None or spec.loader is None:
                    raise ImportError(f"Cannot load spec from {path}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            else:
                # Import as a normal module.
                module = importlib.import_module(path)
        user_router = getattr(module, name)
        if not isinstance(user_router, Starlette):
            raise TypeError(
                f"Object '{name}' in module '{path}' is not a Starlette or FastAPI application. "
                "Please initialize your app by importing and using the appropriate class: "
                "\nfrom starlette.applications import Starlette\n\napp = Starlette(...)\n\n"
                "or\n\nfrom fastapi import FastAPI\n\napp = FastAPI(...)\n\n",
            )
    except ImportError as e:
        raise ImportError(f"Failed to import app module '{path}'") from e
    except AttributeError as e:
        raise AttributeError(f"App '{name}' not found in module '{path}'") from e
    finally:
        os.environ.pop("__LANGGRAPH_DEFER_LOOPBACK_TRANSPORT", None)
    return user_router


user_router: Starlette | None = None
if HTTP_CONFIG:
    if HTTP_CONFIG.get("disable_meta"):
        shadowable_meta_routes = [
            Route(
                "/ok",
                functools.partial(ok, disabled=True),
                methods=["GET"],
                name="ok",
            ),
        ]
        unshadowable_meta_routes = []

    if router_import := HTTP_CONFIG.get("app"):
        user_router = load_custom_app(router_import)
        if user_router:
            user_router.router.lifespan_context = timing.wrap_lifespan_context_aenter(
                user_router.router.lifespan_context,
            )

# Keep the reference to user router's lifespan in case it gets combined with other lifespans.
custom_app_lifespan = None if user_router is None else user_router.router.lifespan_context


if "__inmem" in MIGRATIONS_PATH:
    from server.runtime.routes import get_internal_routes

    if get_internal_routes is not None:
        for route in get_internal_routes():
            unshadowable_meta_routes.insert(0, route)
