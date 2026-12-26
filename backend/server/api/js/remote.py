import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import secrets
import shutil
import ssl
import sys
import tempfile
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from inspect import signature
from typing import Any, Literal, Self, cast

import certifi
import httpx
import meteorjson
import structlog
import uvicorn
from langchain_core.runnables.config import RunnableConfig, merge_configs
from langchain_core.runnables.graph import Edge, Node
from langchain_core.runnables.graph import Graph as DrawableGraph
from langchain_core.runnables.schema import (
    CustomStreamEvent,
    StandardStreamEvent,
    StreamEvent,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from langgraph.store.base import GetOp, Item, ListNamespacesOp, PutOp, SearchOp
from langgraph.types import Command, PregelTask, Send, StateSnapshot
from langgraph_sdk import Auth
from pydantic import BaseModel
from starlette import types
from starlette.applications import Starlette
from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    BaseUser,
)
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection, Request
from starlette.routing import Route

from server.api import config as lg_config
from server.api import store as api_store
from server.api._factory_utils import AccessContext
from server.api.asyncio import NoSignalServer
from server.api.auth.custom import DotDict, ProxyUser, connection_method
from server.api.config import LANGGRAPH_AUTH, LANGGRAPH_AUTH_TYPE
from server.api.js.base import BaseRemotePregel, RemoteInterrupt
from server.api.js.errors import RemoteException
from server.api.js.sse import SSEDecoder, aiter_lines_raw
from server.api.route import ApiResponse
from server.api.schema import Config
from server.api.serde import json_dumpb
from server.api.utils import AuthContext, get_auth_ctx, get_user_id

logger = structlog.stdlib.get_logger(__name__)

# Loopback IPC between the Python parent and its JS subprocess.
# GRAPH_* stay on TCP; the remote server (checkpointer/store + /loopback) is a
# Unix socket except on Windows, where uvicorn cannot bind AF_UNIX.
# Containers colocated in one pod share a network namespace, so each
# entrypoint gets its own TCP range (via the offset below); LANGGRAPH_JS_*_PORT
# overrides any port. The remote socket path includes the pid so API and queue
# workers in one container do not collide.
_BASE_REMOTE_PORT = 5555
_BASE_GRAPH_PORT = 5556
_BASE_GRAPH_HTTP_PORT = 5557


def _js_port_offset(*, is_queue: bool) -> int:
    """Port offset per entrypoint so colocated containers don't collide.

    The queue worker and API server can run as separate containers in a single
    pod (shared network namespace), so the queue worker gets its own range.
    """
    return 10 if is_queue else 0


def _resolve_js_port(base: int, offset: int, override: str | None) -> int:
    """Explicit env override wins; otherwise base port plus entrypoint offset."""
    if override:
        return int(override)
    return base + offset


_JS_PORT_OFFSET = _js_port_offset(is_queue=lg_config.IS_QUEUE_ENTRYPOINT)
REMOTE_PORT = _resolve_js_port(
    _BASE_REMOTE_PORT,
    _JS_PORT_OFFSET,
    os.getenv("LANGGRAPH_JS_REMOTE_PORT"),
)
GRAPH_PORT = _resolve_js_port(
    _BASE_GRAPH_PORT,
    _JS_PORT_OFFSET,
    os.getenv("LANGGRAPH_JS_GRAPH_PORT"),
)
GRAPH_HTTP_PORT = _resolve_js_port(
    _BASE_GRAPH_HTTP_PORT,
    _JS_PORT_OFFSET,
    os.getenv("LANGGRAPH_JS_GRAPH_HTTP_PORT"),
)
REMOTE_SOCKET = (
    None
    if sys.platform == "win32"
    else os.path.join(tempfile.gettempdir(), f"lg-js-r{os.getpid()}.sock")
)
SSL = ssl.create_default_context(cafile=certifi.where())

if (port := int(os.getenv("PORT", "8080"))) and port in (GRAPH_PORT, REMOTE_PORT):
    raise ValueError(
        f"PORT={port} is a reserved port for the JS worker. Please choose a different port.",
    )


def _js_graph_worker_env(**extra: str | None) -> dict[str, str]:
    """Env for the Node graph worker. Unix only: path of the remote UDS."""
    env = {
        "LANGCHAIN_CALLBACKS_BACKGROUND": "true",
        "CHOKIDAR_USEPOLLING": "true",
        **os.environ,
        "LANGGRAPH_JS_REMOTE_PORT": str(REMOTE_PORT),
        "LANGGRAPH_JS_GRAPH_PORT": str(GRAPH_PORT),
        "LANGGRAPH_JS_GRAPH_HTTP_PORT": str(GRAPH_HTTP_PORT),
        **{key: value for key, value in extra.items() if value is not None},
    }
    if REMOTE_SOCKET:
        env["LANGGRAPH_JS_REMOTE_SOCKET"] = REMOTE_SOCKET
    else:
        env.pop("LANGGRAPH_JS_REMOTE_SOCKET", None)
    return env


def _checkpointer_httpx_client() -> httpx.AsyncClient:
    """Client for the remote server: Unix socket, or TCP localhost on Windows."""
    if REMOTE_SOCKET:
        return httpx.AsyncClient(
            base_url="http://loopback",
            limits=httpx.Limits(max_connections=1),
            transport=httpx.AsyncHTTPTransport(uds=REMOTE_SOCKET, verify=SSL),
        )
    return httpx.AsyncClient(
        base_url=f"http://localhost:{REMOTE_PORT}",
        limits=httpx.Limits(max_connections=1),
        transport=httpx.AsyncHTTPTransport(verify=SSL),
    )


# Per-graph context schema, prefetched at startup so get_context_jsonschema stays sync.
_context_jsonschema_cache: dict[str, dict[str, Any] | None] = {}

_client = httpx.AsyncClient(
    base_url=f"http://localhost:{GRAPH_PORT}",
    # Temporarily allow longer idle periods between sidecar response chunks.
    # Connect, write, and pool timeouts remain 3 x HEARTBEAT_MS.
    timeout=httpx.Timeout(15.0, read=30.0),
    limits=httpx.Limits(),
    transport=httpx.AsyncHTTPTransport(verify=SSL),
)


def _snapshot_defaults():
    if not hasattr(StateSnapshot, "interrupts"):
        return {}
    return {"interrupts": tuple()}


def default_command(obj):
    if isinstance(obj, Send):
        return {"node": obj.node, "args": obj.arg}
    if isinstance(obj, ProxyUser):
        return obj.dict()
    raise TypeError


def _js_sidecar_error_message(
    *,
    method: str,
    graph_id: Any,
    status_code: int,
    body: bytes,
) -> str:
    """Best-effort detail string from a non-2xx JS sidecar HTTP response."""
    if not body:
        return f"JS graph {graph_id}/{method} returned HTTP {status_code} with an empty body"
    try:
        parsed = meteorjson.loads(body)
    except meteorjson.JSONDecodeError:
        text = body.decode("utf-8", errors="replace").strip()
        return f"JS graph {graph_id}/{method} returned HTTP {status_code}: {text[:500]}"
    if isinstance(parsed, dict):
        for key in ("message", "detail", "error"):
            value = parsed.get(key)
            if isinstance(value, str) and value:
                return f"JS graph {graph_id}/{method} returned HTTP {status_code}: {value}"
            if isinstance(value, dict):
                nested = value.get("message") or value.get("detail")
                if isinstance(nested, str) and nested:
                    return f"JS graph {graph_id}/{method} returned HTTP {status_code}: {nested}"
    return (
        f"JS graph {graph_id}/{method} returned HTTP {status_code}: "
        f"{body.decode('utf-8', errors='replace')[:500]}"
    )


async def _client_stream(method: str, data: dict[str, Any]):
    graph_id = data.get("graph_id")
    async with _client.stream(
        "POST",
        f"/{graph_id}/{method}",
        headers={
            "Accept": "text/event-stream",
            "Cache-Control": "no-store",
            "Content-Type": "application/json",
        },
        data=meteorjson.dumps(data, default=default_command),
    ) as response:
        if response.is_error:
            raw = await response.aread()
            raise RemoteException(
                f"HTTP_{response.status_code}",
                _js_sidecar_error_message(
                    method=method,
                    graph_id=graph_id,
                    status_code=response.status_code,
                    body=raw,
                ),
            )
        decoder = SSEDecoder()
        async for line in aiter_lines_raw(response):
            sse = decoder.decode(line)
            if sse is not None:
                if sse.event == "error":
                    raise RemoteException(
                        sse.data["error"],
                        sse.data["message"],
                        details={
                            k: v for k, v in sse.data.items() if k not in ("error", "message")
                        },
                    )
                yield sse.data


class NoopModel(BaseModel):
    pass


async def _client_invoke(method: str, data: dict[str, Any]):
    graph_id = data.get("graph_id")
    res = await _client.post(
        f"/{graph_id}/{method}",
        headers={"Content-Type": "application/json"},
        data=meteorjson.dumps(data, default=default_command),
    )
    try:
        result = res.json()
    except json.JSONDecodeError as e:
        # Get the raw response for debugging
        raw = res.text.strip()
        if not raw:
            raise RemoteException(
                "EmptyResponse",
                "Graph returned empty response",
            ) from e
        logger.exception(
            "JS graph returned invalid JSON for method call %s: %s... (truncated)",
            method,
            raw[:50],
        )
        raise RemoteException(
            "InvalidJSON",
            "Graph returned invalid JSON",
        ) from e
    # Check if the JS side returned an error
    if isinstance(result, dict) and result.get("__error__"):
        raise RemoteException(result.get("error", "Unknown"), result.get("message", ""))
    return result


class RemotePregel(BaseRemotePregel):
    def __init__(
        self,
        graph_id: str,
        *,
        config: Config | None = None,
        access_context: AccessContext | None = None,
        factory_context: Any | None = None,
        **kwargs: Any,
    ):
        super().__init__()
        self.graph_id = graph_id
        self.config = config
        self.access_context = access_context
        self.factory_context = factory_context

    async def astream_events(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        *,
        version: Literal["v1", "v2"],
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        if version != "v2":
            raise ValueError("Only v2 of astream_events is supported")

        data = {
            "graph_id": self.graph_id,
            "graph_config": self.config,
            "access_context": self.access_context,
            "factory_context": self.factory_context,
            "graph_name": self.name,
            "command" if isinstance(input, Command) else "input": input,
            "config": self._with_execution_signal(config),
            **kwargs,
        }

        with loopback_grant() as token:
            async for event in _client_stream(
                "streamEvents",
                {**data, "loopback_token": token},
            ):
                if event["event"] == "on_custom_event":
                    yield CustomStreamEvent(**event)
                else:
                    yield StandardStreamEvent(**event)

    async def astream_protocol_events(
        self,
        input: Any,
        config: RunnableConfig | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream native Protocol v2 (``ProtocolEvent``) frames from the sidecar.

        Used only for Protocol v2 event-streaming runs. Requests
        ``stream_protocol: "v3"`` so the sidecar drives the graph through
        LangGraphJS's native v3 stream and forwards protocol-aligned events
        (``{"type": "event", "method", "params"}``) instead of legacy
        ``on_chain_stream`` chunks. The worker feeds these straight into
        ``EventStreamingSession`` via ``normalize_protocol_event``, matching
        the native-graph v3 path. Legacy runs keep using
        :meth:`astream_events` (``version="v2"``).
        """
        data = {
            "graph_id": self.graph_id,
            "graph_config": self.config,
            "access_context": self.access_context,
            "factory_context": self.factory_context,
            "graph_name": self.name,
            "command" if isinstance(input, Command) else "input": input,
            "config": self._with_execution_signal(config),
            "stream_protocol": "v3",
            **kwargs,
        }

        with loopback_grant() as token:
            async for event in _client_stream(
                "streamEvents",
                {**data, "loopback_token": token},
            ):
                yield event

    async def fetch_state_schema(self):
        # A run can fetch its schema through its own graph, so mark this as a read.
        config = self.config or {}
        graph_config = {
            **config,
            "configurable": {
                **(config.get("configurable") or {}),
                "__is_for_execution__": False,
            },
        }
        return await _client_invoke(
            "getSchema",
            {
                "graph_id": self.graph_id,
                "graph_config": self._inject_auth_to_config(graph_config),
                "access_context": "assistants.read",
            },
        )

    async def _refresh_context_jsonschema(self) -> None:
        """Fetch and cache the context schema only when the request succeeds."""
        try:
            schema = await self.fetch_state_schema()
            _context_jsonschema_cache[self.graph_id] = schema.get("config")
        except Exception as e:
            await logger.adebug(
                f"Failed to fetch context schema for JS graph {self.graph_id}; "
                f"its context will not be filtered this attempt: {e}",
                exc_info=e,
            )

    async def prefetch_context_jsonschema(self) -> None:
        await self._refresh_context_jsonschema()

    async def aget_context_jsonschema(self) -> dict:
        """Fetch the context schema under request authentication and cache it on success."""
        if self.graph_id not in _context_jsonschema_cache:
            await self._refresh_context_jsonschema()
        return _context_jsonschema_cache.get(self.graph_id) or {}

    async def fetch_graph(
        self,
        config: RunnableConfig | None = None,
        *,
        xray: int | bool = False,
    ) -> DrawableGraph:
        response = await _client_invoke(
            "getGraph",
            {
                "graph_id": self.graph_id,
                "graph_config": self._inject_auth_to_config(self.config),
                "access_context": self.access_context,
                "graph_name": self.name,
                "config": self._inject_auth_to_config(config),
                "xray": xray,
            },
        )

        nodes: list[Any] = response.pop("nodes")
        edges: list[Any] = response.pop("edges")

        return DrawableGraph(
            {
                data["id"]: Node(
                    data["id"],
                    data["id"],
                    NoopModel,
                    data.get("metadata"),
                )
                for data in nodes
            },
            list(
                {
                    Edge(
                        data["source"],
                        data["target"],
                        data.get("data"),
                        data.get("conditional", False),
                    )
                    for data in edges
                },
            ),
        )

    async def fetch_subgraphs(
        self,
        *,
        namespace: str | None = None,
        config: RunnableConfig | None = None,
        recurse: bool = False,
    ) -> dict[str, dict]:
        return await _client_invoke(
            "getSubgraphs",
            {
                "graph_id": self.graph_id,
                "graph_config": self._inject_auth_to_config(self.config),
                "access_context": self.access_context,
                "graph_name": self.name,
                "namespace": namespace,
                "recurse": recurse,
                "config": self._inject_auth_to_config(config),
            },
        )

    def _convert_state_snapshot(self, item: dict) -> StateSnapshot:
        def _convert_tasks(tasks: list[dict]) -> tuple[PregelTask, ...]:
            result: list[PregelTask] = []
            for task in tasks:
                state = task.get("state")

                if state and isinstance(state, dict) and "config" in state:
                    state = self._convert_state_snapshot(state)

                interrupts: list[RemoteInterrupt] = []
                if task_interrupts := task.get("interrupts"):
                    interrupts = [RemoteInterrupt(raw=i) for i in task_interrupts]

                result.append(
                    PregelTask(
                        task["id"],
                        task["name"],
                        tuple(task["path"]) if task.get("path") else tuple(),
                        # TODO: figure out how to properly deserialise errors
                        task.get("error"),
                        tuple(interrupts),
                        state,
                        task.get("result"),
                    ),
                )
            return tuple(result)

        return StateSnapshot(
            item.get("values"),
            cast("tuple", item.get("next", ())),
            item.get("config"),
            item.get("metadata"),
            item.get("createdAt"),
            item.get("parentConfig"),
            _convert_tasks(item.get("tasks", [])),
            # TODO: add handling of interrupts when multiple resumes land in JS
            **_snapshot_defaults(),
        )

    async def aget_state(
        self,
        config: RunnableConfig,
        *,
        subgraphs: bool = False,
    ) -> StateSnapshot:
        return self._convert_state_snapshot(
            await _client_invoke(
                "getState",
                {
                    "graph_id": self.graph_id,
                    "graph_config": self._inject_auth_to_config(self.config),
                    "access_context": self.access_context,
                    "graph_name": self.name,
                    "config": self._inject_auth_to_config(config),
                    "subgraphs": subgraphs,
                },
            ),
        )

    async def aupdate_state(
        self,
        config: RunnableConfig,
        values: dict[str, Any] | Any,
        as_node: str | None = None,
    ) -> RunnableConfig:
        response = await _client_invoke(
            "updateState",
            {
                "graph_id": self.graph_id,
                "graph_config": self._inject_auth_to_config(self.config),
                "access_context": self.access_context,
                "graph_name": self.name,
                "config": self._inject_auth_to_config(config),
                "values": values,
                "as_node": as_node,
            },
        )
        return RunnableConfig(**response)

    async def aget_state_history(
        self,
        config: RunnableConfig,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[StateSnapshot]:
        async for event in _client_stream(
            "getStateHistory",
            {
                "graph_id": self.graph_id,
                "graph_config": self._inject_auth_to_config(self.config),
                "access_context": self.access_context,
                "graph_name": self.name,
                "config": self._inject_auth_to_config(config),
                "limit": limit,
                "filter": filter,
                "before": before,
            },
        ):
            yield self._convert_state_snapshot(event)

    def get_graph(
        self,
        config: RunnableConfig | None = None,
        *,
        xray: int | bool = False,
    ) -> dict[str, Any]:
        raise NotImplementedError()

    def get_input_schema(self, config: RunnableConfig | None = None) -> type[BaseModel]:
        raise NotImplementedError()

    def get_output_schema(
        self,
        config: RunnableConfig | None = None,
    ) -> type[BaseModel]:
        raise NotImplementedError()

    def config_schema(self) -> type[BaseModel]:
        raise NotImplementedError()

    def get_context_jsonschema(self) -> dict:
        return _context_jsonschema_cache.get(self.graph_id) or {}

    async def invoke(self, input: Any, config: RunnableConfig | None = None):
        raise NotImplementedError()

    def copy(self, update: dict[str, Any] | None = None) -> Self:
        attrs = {**self.__dict__, **(update or {})}
        return self.__class__(**attrs)

    def _with_execution_signal(
        self,
        config: RunnableConfig | None,
    ) -> RunnableConfig | None:
        # The sidecar builds a run's graph from the run config, not graph_config.
        signal = ((self.config or {}).get("configurable") or {}).get(
            "__is_for_execution__",
        )
        if signal is None:
            return config
        config = config or {}
        return {
            **config,
            "configurable": {
                **(config.get("configurable") or {}),
                "__is_for_execution__": signal,
            },
        }

    async def fetch_nodes_executed(self):
        result = await _client_invoke("getNodesExecuted", {"graph_id": self.graph_id})
        await logger.adebug(
            f"Fetched {result['nodesExecuted']} nodes executed",
            nodes_executed=result["nodesExecuted"],
            graph_id=self.graph_id,
        )
        return result["nodesExecuted"]

    def _inject_auth_to_config(self, config: RunnableConfig | Config):
        if ctx := get_auth_ctx():
            user_id = get_user_id(cast("BaseUser | None", ctx.user))

            # Skip if cannot serialize the user to JSON
            if not hasattr(ctx.user, "model_dump"):
                return config

            return merge_configs(
                config,
                {
                    "configurable": {
                        "langgraph_auth_user": ctx.user,
                        "langgraph_auth_user_id": user_id,
                        "langgraph_auth_permissions": list(ctx.permissions),
                    },
                },
            )

        return config


# A crash loop is this many JS process exits within JS_PROCESS_CRASH_LOOP_SECS,
# and takes the API down. Exits further apart, even many over the server's
# life, restart the process.
JS_PROCESS_CRASH_LOOP_EXITS = 4
JS_PROCESS_CRASH_LOOP_SECS = 600


def _is_crash_loop(exits: deque[float]) -> bool:
    return len(exits) == exits.maxlen and exits[-1] - exits[0] < JS_PROCESS_CRASH_LOOP_SECS


async def run_js_process(paths_str: str | None, watch: bool = False):
    # check if tsx is available
    tsx_path = shutil.which("tsx")
    if tsx_path is None:
        raise FileNotFoundError(
            "tsx not found in PATH. Please upgrade to latest LangGraph CLI to support running JS graphs.",
        )
    attempt = 0
    exits: deque[float] = deque(maxlen=JS_PROCESS_CRASH_LOOP_EXITS)
    while (current_task := asyncio.current_task()) and not current_task.cancelled():
        client_file = os.path.join(os.path.dirname(__file__), "client.mts")
        client_preload_file = os.path.join(
            os.path.dirname(__file__),
            "src",
            "preload.mjs",
        )

        args = (
            (
                "tsx",
                "watch",
                "--import",
                client_preload_file,
                client_file,
                "--skip-schema-cache",
            )
            if False
            else ("tsx", "--import", client_preload_file, client_file)
        )
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                env=_js_graph_worker_env(
                    LANGSERVE_GRAPHS=paths_str,
                    NODE_ENV="development" if watch else "production",
                ),
            )
            logger.info(
                "Started JS graphs process",
                pid=process.pid,
                attempt=attempt,
                args=args,
            )
            code = await process.wait()
            logger.error(
                "JS graphs process exited unexpectedly",
                pid=process.pid,
                exit_code=code,
                attempt=attempt,
            )
            raise Exception(f"JS process exited with code {code}")
        except asyncio.CancelledError:
            logger.info("Terminating JS graphs process")
            if process is not None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                    await process.wait()
            raise
        except Exception:
            exits.append(time.monotonic())
            if _is_crash_loop(exits):
                raise
            logger.warning("Restarting JS process", recent_exits=len(exits))
            attempt += 1


async def run_js_http_process(
    paths_str: str | None,
    http_config: dict,
    watch: bool = False,
):
    # check if tsx is available
    tsx_path = shutil.which("tsx")
    if tsx_path is None:
        raise FileNotFoundError(
            "tsx not found in PATH. Please upgrade to latest LangGraph CLI to support running JS graphs.",
        )

    attempt = 0
    exits: deque[float] = deque(maxlen=JS_PROCESS_CRASH_LOOP_EXITS)
    while (current_task := asyncio.current_task()) and not current_task.cancelled():
        client_file = os.path.join(os.path.dirname(__file__), "client.http.mts")
        args = ("tsx", "watch", client_file) if watch else ("tsx", client_file)
        pid = None
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                env={
                    "LANGGRAPH_HTTP": meteorjson.dumps(http_config),
                    "LANGSERVE_GRAPHS": paths_str,
                    "LANGCHAIN_CALLBACKS_BACKGROUND": "true",
                    "NODE_ENV": "development" if watch else "production",
                    "CHOKIDAR_USEPOLLING": "true",
                    **os.environ,
                    # Pin the child to the parent's resolved ports.
                    "LANGGRAPH_JS_REMOTE_PORT": str(REMOTE_PORT),
                    "LANGGRAPH_JS_GRAPH_PORT": str(GRAPH_PORT),
                    "LANGGRAPH_JS_GRAPH_HTTP_PORT": str(GRAPH_HTTP_PORT),
                },
            )

            pid = process.pid
            logger.info(
                "Started JS HTTP process",
                pid=pid,
                attempt=attempt,
                args=args,
            )

            code = await process.wait()
            logger.error(
                "JS HTTP process exited unexpectedly",
                pid=pid,
                exit_code=code,
                attempt=attempt,
            )
            raise Exception(f"JS HTTP process exited with code {code}")

        except asyncio.CancelledError:
            logger.info("Shutting down JS HTTP process [%d]", pid or -1)
            if process is not None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                    await process.wait()
            raise
        except Exception:
            exits.append(time.monotonic())
            if _is_crash_loop(exits):
                logger.exception("JS HTTP process failed")
                raise
            logger.warning("Restarting JS HTTP process", recent_exits=len(exits))
            attempt += 1


_BAD_SURROGATE_RE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")
_BAD_ESCAPE_RE = re.compile(r"\\(?![\"\\/bfnrtu])")


def _safe_json_loads(data: bytes):
    """Attempt *meteorjson.loads* first; if it fails, repair common escape issues.

    For a time, we had a bug in our surrogate cleanup in serde.py, which
    allowed sequences containing a stray backslash to be stored which would
    then fail upon loading. This function attempts to repair those sequences.
    """
    try:
        return meteorjson.loads(data)
    except meteorjson.JSONDecodeError:
        txt = data.decode("utf-8", "replace")
        txt = _BAD_ESCAPE_RE.sub(r"\\\\", txt)
        txt = _BAD_SURROGATE_RE.sub("", txt)
        return json.loads(txt)


class PassthroughSerialiser(SerializerProtocol):
    def dumps(self, obj: Any) -> bytes:
        return json_dumpb(obj)

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        return "json", json_dumpb(obj)

    def loads(self, data: bytes) -> Any:
        return _safe_json_loads(data)

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        type, payload = data
        if type != "json":
            raise ValueError(f"Unsupported type {type}")
        return _safe_json_loads(payload)


async def _get_passthrough_checkpointer():
    from server.api import _checkpointer as api_checkpointer  # noqa: PLC0415

    checkpointer = await api_checkpointer.get_checkpointer()
    # The in-memory runtime returns the saver Python graphs share, so swap the
    # serde on a copy; the copy still shares the saved data. Other runtimes
    # return a fresh saver per call.
    if isinstance(checkpointer, InMemorySaver):
        checkpointer = copy.copy(checkpointer)
    # This checkpointer does not attempt to revive LC-objects.
    # Instead, it will pass through the JSON values as-is.
    checkpointer.serde = PassthroughSerialiser()

    return checkpointer


async def _get_passthrough_store():
    return await api_store.get_store()


async def _put_writes(checkpointer: Any, payload: dict) -> None:
    task_path = payload.get("taskPath")
    # A saver written before `task_path` existed doesn't take it.
    if task_path and "task_path" in signature(checkpointer.aput_writes).parameters:
        await checkpointer.aput_writes(
            payload["config"],
            payload["writes"],
            payload["taskId"],
            task_path=task_path,
        )
    else:
        await checkpointer.aput_writes(
            payload["config"],
            payload["writes"],
            payload["taskId"],
        )


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _await_until_disconnect(
    request: Request,
    awaitable: Awaitable[Any],
) -> tuple[bool, Any]:
    """Await `awaitable`, cancelling it if the client goes away first.

    Starlette does not cancel a plain request handler when the client
    disconnects, so a JS fetch that times out would otherwise leave its
    checkpointer/store call (and the gRPC call under it) running.
    """
    task = asyncio.ensure_future(awaitable)
    watcher = asyncio.create_task(_wait_for_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            {task, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        watcher.cancel()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    if task not in done:
        return False, None
    return True, task.result()


def wrap_handler(cb: Callable[[dict], Awaitable[Any]]):
    async def wrapped(request: Request):
        try:
            payload = meteorjson.loads(await request.body())
            completed, result = await _await_until_disconnect(request, cb(payload))
            if not completed:
                await logger.awarning(
                    "Client disconnected, cancelled remote handler",
                    path=request.url.path,
                )
                return ApiResponse({"error": "client disconnected"}, status_code=499)
            return ApiResponse(result)
        except ValueError as exc:
            await logger.aexception("ValueError calling remote handler", exc_info=exc)
            return ApiResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            await logger.aexception("Error calling remote handler", exc_info=exc)
            return ApiResponse({"error": str(exc)}, status_code=500)

    return wrapped


# Setup a HTTP server on top of CHECKPOINTER_SOCKET unix socket
# used by `client.mts` to communicate with the Python checkpointer
async def run_remote_checkpointer():
    async def checkpointer_list(payload: dict):
        """Search checkpoints"""

        result = []
        checkpointer = await _get_passthrough_checkpointer()
        async for item in checkpointer.alist(
            config=payload.get("config"),
            limit=int(payload.get("limit") or 10),
            before=payload.get("before"),
            filter=payload.get("filter"),
        ):
            result.append(item)

        return result

    async def checkpointer_put(payload: dict):
        """Put the new checkpoint metadata"""

        checkpointer = await _get_passthrough_checkpointer()
        return await checkpointer.aput(
            payload["config"],
            payload["checkpoint"],
            payload["metadata"],
            payload.get("new_versions", {}),
        )

    async def checkpointer_get_tuple(payload: dict):
        """Get actual checkpoint values (reads)"""
        checkpointer = await _get_passthrough_checkpointer()
        return await checkpointer.aget_tuple(config=payload["config"])

    async def checkpointer_put_writes(payload: dict):
        """Put actual checkpoint values (writes)"""

        await _put_writes(await _get_passthrough_checkpointer(), payload)

    async def store_batch(payload: dict):
        """Batch operations on the store"""
        operations = payload.get("operations", [])

        if not operations:
            raise ValueError("No operations provided")

        # Convert raw operations to proper objects
        processed_operations = []
        for op in operations:
            if "value" in op:
                processed_operations.append(
                    PutOp(
                        namespace=tuple(op["namespace"]),
                        key=op["key"],
                        value=op["value"],
                    ),
                )
            elif "namespace_prefix" in op:
                processed_operations.append(
                    SearchOp(
                        namespace_prefix=tuple(op["namespace_prefix"]),
                        filter=op.get("filter"),
                        limit=op.get("limit", 10),
                        offset=op.get("offset", 0),
                    ),
                )

            elif "namespace" in op and "key" in op:
                processed_operations.append(
                    GetOp(namespace=tuple(op["namespace"]), key=op["key"]),
                )
            elif "match_conditions" in op:
                processed_operations.append(
                    ListNamespacesOp(
                        match_conditions=tuple(op["match_conditions"]),
                        max_depth=op.get("max_depth"),
                        limit=int(op.get("limit", 100)),
                        offset=op.get("offset", 0),
                    ),
                )
            else:
                raise ValueError(f"Unknown operation type: {op}")

        store = await _get_passthrough_store()
        results = await store.abatch(processed_operations)

        # Handle potentially undefined or non-dict results
        processed_results = []
        # Result is of type: Union[Item, list[Item], list[tuple[str, ...]], None]
        for result in results:
            if isinstance(result, Item):
                processed_results.append(result.dict())
            elif isinstance(result, dict):
                processed_results.append(result)
            elif isinstance(result, list):
                coerced = []
                for res in result:
                    if isinstance(res, Item):
                        coerced.append(res.dict())
                    elif isinstance(res, tuple):
                        coerced.append(list(res))
                    elif res is None:
                        coerced.append(res)
                    else:
                        coerced.append(str(res))
                processed_results.append(coerced)
            elif result is None:
                processed_results.append(None)
            else:
                processed_results.append(str(result))
        return processed_results

    async def store_get(payload: dict):
        """Get store data"""
        namespaces = payload.get("namespace")
        key = payload.get("key")

        if not namespaces or not key:
            raise ValueError("Both namespaces and key are required")

        namespaces = tuple(namespaces)

        store = await _get_passthrough_store()
        result = await store.aget(namespaces, key)

        return result

    async def store_put(payload: dict):
        """Put the new store data"""

        namespace = tuple(payload["namespace"])
        key = payload["key"]
        value = payload["value"]
        index = payload.get("index")

        store = await _get_passthrough_store()
        await store.aput(namespace, key, value, index=index)

        return {"success": True}

    async def store_search(payload: dict):
        """Search stores"""
        namespace_prefix = tuple(payload["namespace_prefix"])
        filter = payload.get("filter")
        limit = payload.get("limit", 10)
        offset = payload.get("offset", 0)
        query = payload.get("query")

        store = await _get_passthrough_store()
        result = await store.asearch(
            namespace_prefix,
            filter=filter,
            limit=limit,
            offset=offset,
            query=query,
        )

        return [item.dict() for item in result]

    async def store_delete(payload: dict):
        """Delete store data"""

        namespace = tuple(payload["namespace"])
        key = payload["key"]

        store = await _get_passthrough_store()
        await store.adelete(namespace, key)

        return {"success": True}

    async def store_list_namespaces(payload: dict):
        """List all namespaces"""
        prefix = tuple(payload.get("prefix", [])) or None
        suffix = tuple(payload.get("suffix", [])) or None
        max_depth = payload.get("max_depth")
        limit = payload.get("limit", 100)
        offset = payload.get("offset", 0)

        store = await _get_passthrough_store()
        result = await store.alist_namespaces(
            prefix=prefix,
            suffix=suffix,
            max_depth=max_depth,
            limit=limit,
            offset=offset,
        )

        return [list(ns) for ns in result]

    remote = Starlette(
        routes=[
            Route(
                "/checkpointer_get_tuple",
                wrap_handler(checkpointer_get_tuple),
                methods=["POST"],
            ),
            Route(
                "/checkpointer_list",
                wrap_handler(checkpointer_list),
                methods=["POST"],
            ),
            Route(
                "/checkpointer_put",
                wrap_handler(checkpointer_put),
                methods=["POST"],
            ),
            Route(
                "/checkpointer_put_writes",
                wrap_handler(checkpointer_put_writes),
                methods=["POST"],
            ),
            Route("/store_get", wrap_handler(store_get), methods=["POST"]),
            Route("/store_put", wrap_handler(store_put), methods=["POST"]),
            Route("/store_delete", wrap_handler(store_delete), methods=["POST"]),
            Route("/store_search", wrap_handler(store_search), methods=["POST"]),
            Route(
                "/store_list_namespaces",
                wrap_handler(store_list_namespaces),
                methods=["POST"],
            ),
            Route("/store_batch", wrap_handler(store_batch), methods=["POST"]),
            Route("/ok", lambda _: ApiResponse({"ok": True}), methods=["GET"]),
        ],
    )

    log_kwargs = {
        # We need to _explicitly_ set these values in order
        # to avoid reinitialising the logger, which removes
        # the structlog logger setup before.
        # See: https://github.com/encode/uvicorn/blob/8f4c8a7f34914c16650ebd026127b96560425fde/uvicorn/config.py#L357-L393
        "log_config": None,
        "log_level": None,
        "access_log": True,
    }
    if REMOTE_SOCKET:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(REMOTE_SOCKET)
        server = NoSignalServer(
            uvicorn.Config(loopback_to_api(remote), uds=REMOTE_SOCKET, **log_kwargs),
        )
    else:
        # Windows: checkpointer/store over TCP, no /loopback client.
        server = NoSignalServer(
            uvicorn.Config(remote, host="127.0.0.1", port=REMOTE_PORT, **log_kwargs),
        )
    try:
        await server.serve()
    finally:
        if REMOTE_SOCKET:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(REMOTE_SOCKET)


LOOPBACK_PREFIX = "/loopback"
"""Path on the Unix remote socket under which JS graphs reach this server's API."""

LOOPBACK_RUN_HEADER = b"x-langgraph-loopback-run"
"""Header the JS worker sends so loopback calls run as the stream's user."""

_LOOPBACK_GRANTS: dict[str, Auth.types.BaseAuthContext | None] = {}
"""Live JS graph streams, and the auth context each stream's loopback calls use."""

_MISSING = object()


@contextlib.contextmanager
def loopback_grant() -> Iterator[str]:
    """Map one JS graph stream to the run's auth context.

    Python graphs' in-process calls keep the run's AuthContext ContextVar
    because they stay on the same asyncio task. A JS graph's call arrives on
    the Unix-socket uvicorn task, where that var is empty, so the stream
    carries this token and loopback_to_api restores the context.
    """
    token = secrets.token_urlsafe(32)
    _LOOPBACK_GRANTS[token] = get_auth_ctx()
    try:
        yield token
    finally:
        _LOOPBACK_GRANTS.pop(token, None)


def _loopback_api_path(path: str) -> str | None:
    """Return the API path for a `/loopback/...` request, or `None` if it isn't one."""
    if path == LOOPBACK_PREFIX:
        return "/"
    if not path.startswith(f"{LOOPBACK_PREFIX}/"):
        return None
    return path.removeprefix(LOOPBACK_PREFIX) or "/"


def _loopback_grant(
    scope: types.Scope,
    grants: Mapping[str, Auth.types.BaseAuthContext | None],
) -> Auth.types.BaseAuthContext | object | None:
    """The run's auth context, or _MISSING if this isn't a live loopback call."""
    token: str | None = None
    for name, value in scope.get("headers") or ():
        if name == LOOPBACK_RUN_HEADER:
            token = value.decode()
            break
    if token is None or token not in grants:
        return _MISSING
    return grants[token]


def loopback_to_api(
    remote: types.ASGIApp,
    grants: Mapping[str, Auth.types.BaseAuthContext | None] | None = None,
) -> types.ASGIApp:
    """Serve JS graphs' SDK calls in process, the way Python graphs' `get_client()` does.

    A Python graph's SDK client reaches the API in memory at `root_path="/noauth"`,
    with its run's auth context still set. A JS graph sends the same calls over
    the Unix remote socket; a live grant header restores that run's user
    before the API handler runs. Unix only. Windows does not mount this.
    """
    if grants is None:
        grants = _LOOPBACK_GRANTS

    async def app(scope: types.Scope, receive: types.Receive, send: types.Send) -> None:
        api_path = _loopback_api_path(scope.get("path", "")) if scope["type"] == "http" else None
        ctx = _loopback_grant(scope, grants) if api_path is not None else _MISSING
        if api_path is None or ctx is _MISSING:
            await remote(scope, receive, send)
            return
        from server.api.server import app as api  # noqa: PLC0415

        scope = {
            **scope,
            "root_path": "/noauth",
            "path": api_path,
            "raw_path": api_path.encode(),
        }
        reset = AuthContext.set(cast("Auth.types.BaseAuthContext | None", ctx))
        try:
            await api(scope, receive, send)
        finally:
            AuthContext.reset(reset)

    return app


class DisableHttpxLoggingContextManager(contextlib.AbstractContextManager):
    """
    Disable HTTP/1.1 200 OK logs spamming stdout.
    """

    filter: logging.Filter

    def __init__(self, filter: Callable[[logging.LogRecord], bool] | None = None):
        self.filter = filter or (lambda record: "200 OK" not in record.getMessage())

    def __enter__(self):
        logging.getLogger("httpx").addFilter(self.filter)

    def __exit__(self, exc_type, exc_value, traceback):
        logging.getLogger("httpx").removeFilter(self.filter)


async def wait_until_js_ready(
    bg_tasks: set[asyncio.Task] | None = None,
):
    from server.api.config import JS_READY_TIMEOUT_SECS  # noqa: PLC0415

    poll_interval = 0.5
    max_attempts = int(JS_READY_TIMEOUT_SECS / poll_interval)

    with DisableHttpxLoggingContextManager():
        async with (
            httpx.AsyncClient(
                base_url=f"http://localhost:{GRAPH_PORT}",
                limits=httpx.Limits(max_connections=1),
                transport=httpx.AsyncHTTPTransport(verify=SSL),
            ) as graph_client,
            _checkpointer_httpx_client() as checkpointer_client,
        ):
            attempt = 0
            graph_ready = False
            while (current_task := asyncio.current_task()) and not current_task.cancelled():
                if bg_tasks:
                    for task in bg_tasks:
                        if task.done():
                            exc = task.exception() if not task.cancelled() else None
                            logger.error(
                                "JS background task finished while waiting for JS ready",
                                task_name=task.get_name(),
                                task_cancelled=task.cancelled(),
                                task_exception=repr(exc) if exc else None,
                            )
                            raise RuntimeError(
                                f"JS background task '{task.get_name()}' died during startup",
                            ) from exc
                try:
                    if not graph_ready:
                        res = await graph_client.get("/ok")
                        res.raise_for_status()
                        graph_ready = True
                    res = await checkpointer_client.get("/ok")
                    res.raise_for_status()
                    return
                except httpx.HTTPError as exc:
                    if attempt > max_attempts:
                        logger.exception(
                            "Timed out waiting for JS process to become ready",
                            attempts=attempt,
                            timeout_secs=JS_READY_TIMEOUT_SECS,
                            graph_ready=graph_ready,
                        )
                        raise
                    else:
                        if attempt % 20 == 0 and attempt > 0:
                            logger.warning(
                                "Still waiting for JS process to become ready",
                                attempts=attempt,
                                elapsed_seconds=attempt * poll_interval,
                                timeout_secs=JS_READY_TIMEOUT_SECS,
                                graph_ready=graph_ready,
                                last_error=repr(exc),
                            )
                        attempt += 1
                        await asyncio.sleep(poll_interval)


async def js_healthcheck():
    with DisableHttpxLoggingContextManager():
        async with (
            httpx.AsyncClient(
                base_url=f"http://localhost:{GRAPH_PORT}",
                limits=httpx.Limits(max_connections=1),
                transport=httpx.AsyncHTTPTransport(verify=SSL),
            ) as graph_client,
            _checkpointer_httpx_client() as checkpointer_client,
        ):
            graph_passed = False
            try:
                res = await graph_client.get("/ok")
                res.raise_for_status()
                graph_passed = True
                res = await checkpointer_client.get("/ok")
                res.raise_for_status()
                return True
            except httpx.HTTPError as exc:
                logger.warning(
                    "JS healthcheck failed. Either the JS server is not running or the event loop is blocked by a CPU-intensive task.",
                    graph_passed=graph_passed,
                    error=exc,
                )
                raise HTTPException(
                    status_code=500,
                    detail="JS healthcheck failed. Either the JS server is not running or the event loop is blocked by a CPU-intensive task.",
                ) from exc


class CustomJsAuthBackend(AuthenticationBackend):
    ls_auth: AuthenticationBackend | None

    def __init__(
        self,
        disable_studio_auth: bool = False,
        allow_langsmith_api_keys: bool | None = None,
    ):
        from server.api.utils.cache import LRUCache  # noqa: PLC0415

        self.allow_langsmith_api_keys = allow_langsmith_api_keys
        self.ls_auth = None
        if not disable_studio_auth and LANGGRAPH_AUTH_TYPE == "langsmith":
            from server.api.auth.langsmith.backend import (  # noqa: PLC0415
                LangsmithAuthBackend,
            )

            self.ls_auth = LangsmithAuthBackend()
        self.ttl_cache: LRUCache | None = None
        self.cache_keys: list[str] | None = None
        if LANGGRAPH_AUTH is None:
            raise ValueError("LANGGRAPH_AUTH is not set")
        if cache := LANGGRAPH_AUTH.get("cache"):
            keys = cache.get("cache_keys", [])
            if not isinstance(keys, list):
                raise ValueError(
                    f"LANGGRAPH_AUTH.cache.cache_keys must be a list. Got: {keys}",
                )
            self.cache_keys = [key.lower() for key in keys]
            self.ttl_cache = LRUCache(
                max_size=cache.get("max_size", 1000),
                ttl=cache.get("ttl_seconds", 60),
            )

    async def authenticate(
        self,
        conn: HTTPConnection,
    ) -> tuple[AuthCredentials, BaseUser] | None:
        ls_auth = self.ls_auth
        authorization = conn.headers.get("authorization")
        use_langsmith = ls_auth is not None and (
            # Studio auth uses the "langsmith" scheme.
            conn.headers.get("x-auth-scheme") == "langsmith"
            # LangSmith API keys travel on the Authorization header.
            or (
                bool(self.allow_langsmith_api_keys)
                and (authorization is None or authorization.strip() == "")
            )
        )
        if use_langsmith:
            result = await ls_auth.authenticate(conn)
            handler = "langsmith"
        else:
            result = await self._authenticate_js(conn)
            handler = "custom"
        await logger.ainfo("Resolved authentication handler", auth_handler=handler)
        return result

    async def _authenticate_js(
        self,
        conn: HTTPConnection,
    ) -> tuple[AuthCredentials, BaseUser] | None:
        headers = dict(conn.headers)
        # need to remove content-length to prevent confusing the HTTP client
        headers.pop("content-length", None)
        headers["x-langgraph-auth-url"] = str(conn.url)
        headers["x-langgraph-auth-method"] = connection_method(conn.scope)
        cache_key = None
        if self.cache_keys:
            cache_key = tuple((k, headers[k]) for k in self.cache_keys if k in headers)
            if cache_key and self.ttl_cache is not None:
                cached = await self.ttl_cache.get(cache_key)
                if cached:
                    return cached

        res = await _client.post("/auth/authenticate", headers=headers)
        data = res.json()

        if data.get("error"):
            status = data.get("status") or 403
            headers = data.get("headers")
            message = data.get("message") or "Unauthorized"

            raise HTTPException(status_code=status, detail=message, headers=headers)
        result = AuthCredentials(data["scopes"]), ProxyUser(DotDict(data["user"]))
        if cache_key:
            self.ttl_cache.set(cache_key, result)

        return result


async def handle_js_auth_event(
    ctx: Auth.types.AuthContext,
    value: dict,
) -> Auth.types.FilterType | None:
    if hasattr(ctx.user, "dict") and callable(ctx.user.dict):
        user = ctx.user.dict()
    else:
        user = {
            "is_authenticated": ctx.user.is_authenticated,
            "display_name": ctx.user.display_name,
            "identity": ctx.user.identity,
            "permissions": ctx.user.permissions,
        }

    res = await _client.post(
        "/auth/authorize",
        headers={"Content-Type": "application/json"},
        data=json_dumpb(
            {
                "resource": ctx.resource,
                "action": ctx.action,
                "value": value,
                "context": (
                    {
                        "user": user,
                        "scopes": ctx.permissions,
                    }
                    if ctx
                    else None
                ),
            },
        ),
    )

    response = res.json()

    if response.get("error"):
        status = response.get("status") or 403
        headers = response.get("headers")
        message = response.get("message") or "Unauthorized"

        raise HTTPException(status_code=status, detail=message, headers=headers)

    filters = cast("Auth.types.FilterType | None", response.get("filters"))

    try:
        _apply_auth_mutations(value, response.get("mutations"))
    except _RefusedAuthMutation as error:
        raise HTTPException(
            status_code=500,
            detail=f"JS auth handler result could not be applied: {error}",
        ) from error

    return filters


_MutationKey = str | int
_MutationContainer = dict[str, Any] | list[Any] | tuple[Any, ...]
_UNADDRESSABLE_MUTATION = "a mutation does not address the request payload"


class _RefusedAuthMutation(Exception):
    pass


def _apply_auth_mutations(payload: dict[str, Any], mutations: Any) -> None:
    if not isinstance(mutations, list):
        raise _RefusedAuthMutation("the sidecar returned no mutation list")
    for mutation in mutations:
        path = _mutation_path(mutation)
        if "value" in mutation:
            _write(payload, path, mutation["value"])
        elif len(path) > 1:
            _remove(payload, path)
        else:
            raise _RefusedAuthMutation(
                f"a mutation removes the route-owned key {path[0]!r}",
            )


def _mutation_path(mutation: Any) -> list[_MutationKey]:
    path = mutation.get("path") if isinstance(mutation, dict) else None
    if (
        isinstance(path, list)
        and path
        and all(isinstance(key, str) or type(key) is int for key in path)
    ):
        return path
    raise _RefusedAuthMutation("a mutation is malformed")


def _write(container: _MutationContainer, path: list[_MutationKey], value: Any) -> Any:
    key = path[0]
    if len(path) > 1:
        return _with_member(
            container,
            key,
            _write(_child(container, key), path[1:], value),
        )
    existing = _member(container, key)
    return _with_member(container, key, _keeping_existing_type(existing, value))


def _remove(container: _MutationContainer, path: list[_MutationKey]) -> Any:
    key = path[0]
    if len(path) > 1:
        return _with_member(container, key, _remove(_child(container, key), path[1:]))
    if not (isinstance(container, dict) and _addresses(container, key)):
        raise _RefusedAuthMutation(_UNADDRESSABLE_MUTATION)
    container.pop(key, None)
    return container


def _addresses(container: Any, key: _MutationKey) -> bool:
    if isinstance(container, dict):
        return isinstance(key, str)
    if isinstance(container, list | tuple):
        return type(key) is int and 0 <= key < len(container)
    return False


def _member(container: _MutationContainer, key: _MutationKey) -> Any:
    if not _addresses(container, key):
        raise _RefusedAuthMutation(_UNADDRESSABLE_MUTATION)
    return container.get(key) if isinstance(container, dict) else container[key]


def _child(container: _MutationContainer, key: _MutationKey) -> _MutationContainer:
    child = _member(container, key)
    if not isinstance(child, dict | list | tuple):
        raise _RefusedAuthMutation(_UNADDRESSABLE_MUTATION)
    return child


def _with_member(container: _MutationContainer, key: _MutationKey, value: Any) -> Any:
    if isinstance(container, tuple):
        return (*container[:key], value, *container[key + 1 :])
    container[key] = value
    return container


def _keeping_existing_type(existing: Any, replacement: Any) -> Any:
    if isinstance(existing, tuple) and isinstance(replacement, list):
        return tuple(replacement)
    return replacement


class JSCustomHTTPProxyMiddleware:
    def __init__(self, app: types.ASGIApp) -> None:
        self.app = app
        self.proxy_client = httpx.AsyncClient(
            base_url=f"http://localhost:{GRAPH_HTTP_PORT}",
            timeout=httpx.Timeout(None),
            limits=httpx.Limits(),
            transport=httpx.AsyncHTTPTransport(verify=SSL),
        )

    async def __call__(
        self,
        scope: types.Scope,
        receive: types.Receive,
        send: types.Send,
    ) -> None:
        if scope["type"] != "http" or "__langgraph_check" in scope["path"]:
            # TODO: add support for proxying `websockets``
            await self.app(scope, receive, send)
            return

        # First, check if the request can be handled by the JS server
        with DisableHttpxLoggingContextManager(
            filter=lambda record: "__langgraph_check" not in record.getMessage(),
        ):
            res = await self.proxy_client.options(
                "/__langgraph_check",
                headers={
                    "x-langgraph-method": scope["method"],
                    "x-langgraph-path": scope["path"],
                },
            )

        input_buffer: deque[types.Message] = deque()

        async def yield_to_python(node_request: httpx.Response):
            nonlocal input_buffer

            async def replay_request():
                if input_buffer:
                    if node_request.headers.get("x-langgraph-body") == "true":
                        input_buffer.clear()
                        return {
                            "type": "http.request",
                            "body": await node_request.aread(),
                            "more_body": False,
                        }

                    return input_buffer.popleft()
                else:
                    return await receive()

            async def send_with_extra_headers(message: types.Message):
                if message["type"] == "http.response.start":
                    headers = MutableHeaders(scope=message)
                    for k, v in node_request.headers.items():
                        if k in (
                            "content-length",
                            "content-encoding",
                            "content-type",
                            "transfer-encoding",
                            "connection",
                            "keep-alive",
                            "x-langgraph-body",
                            "x-langgraph-status",
                        ):
                            continue

                        # Respect existing headers set by the Python server
                        headers.append(k, headers.get(k, None) or v)

                await send(message)

            return await self.app(scope, replay_request, send_with_extra_headers)

        # If the JS server does not handle the request, yield the control back to the
        # Python server.
        if not res.is_success:
            return await yield_to_python(res)

        # Stream request body
        async def upload_request_body() -> AsyncIterator[bytes]:
            nonlocal input_buffer

            more_body = True
            while more_body:
                message = await receive()
                input_buffer.append(message)

                more_body = message.get("more_body", False)
                yield message.get("body", b"")

        # Make the proxied request
        async with self.proxy_client.stream(
            scope["method"],
            scope["path"],
            params=scope["query_string"],
            headers={
                k.decode("latin-1"): v.decode("latin-1")
                for k, v in scope["headers"]
                if k.lower() not in (b"host", b"content-length")
            },
            content=upload_request_body(),
        ) as response:
            if (
                response.status_code == 404
                and response.headers.get("x-langgraph-status") == "not-found"
            ):
                return await yield_to_python(response)

            # Send the response headers
            await send(
                {
                    "type": "http.response.start",
                    "status": response.status_code,
                    "headers": [
                        (k.encode("latin-1"), v.encode("latin-1"))
                        for k, v in response.headers.items()
                        if k.lower() not in (b"transfer-encoding",)
                    ],
                },
            )

            # Stream the response body
            async for chunk in response.aiter_raw():
                await send(
                    {"type": "http.response.body", "body": chunk, "more_body": True},
                )

            # Send the final empty chunk to indicate the end of the response
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.proxy_client.aclose()
