import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, cast
from urllib.parse import urlencode
from uuid import UUID

import meteorjson
import structlog
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException
from starlette.responses import Response, StreamingResponse

from server.api.asyncio import ValueEvent
from server.api.errors import UserInterrupt
from server.api.feature_flags import IS_POSTGRES_OR_GRPC_BACKEND
from server.api.graph import _validate_assistant_id
from server.api.models.run import create_valid_run
from server.api.route import ApiRequest, ApiResponse, ApiRoute
from server.api.schema import (
    CRON_FIELDS,
    RUN_FIELDS,
    Run,
)
from server.api.serde import json_dumpb, json_loads
from server.api.sse import EventSourceResponse
from server.api.utils import (
    fetchone,
    get_pagination_headers,
    uuid7,
    validate_select_columns,
    validate_stream_id,
    validate_timezone,
    validate_uuid,
)
from server.api.validation import (
    CronCountRequest,
    CronCreate,
    CronPatch,
    CronSearch,
    RunBatchCreate,
    RunCreateStateful,
    RunCreateStateless,
    RunCreateStreamingStateful,
    RunCreateStreamingStateless,
    RunsCancel,
    ThreadCronCreate,
)
from server.api.webhook import validate_or_drop_webhook
from server.runtime.database import connect
from server.runtime.retry import retry_db

if IS_POSTGRES_OR_GRPC_BACKEND:
    from server.api.grpc.ops import Crons, Runs, Threads
else:
    from server.runtime.ops import Crons, Runs, Threads

logger = structlog.stdlib.get_logger(__name__)


def parse_stream_mode_param(stream_mode_param: str | None) -> list[str]:
    """Parse stream_mode query parameter. We use this to support the query param format used by the SDK.

    Supports:
    - Single values: "values" -> ["values"]
    - JSON arrays: '["values","messages-tuple","updates"]' -> ["values", "messages-tuple", "updates"]
    - Empty/None: None -> []
    """
    if not stream_mode_param:
        return []

    # Try to parse as JSON array first
    if stream_mode_param.startswith("["):
        try:
            parsed = meteorjson.loads(stream_mode_param)
            if isinstance(parsed, list):
                return parsed
        except meteorjson.JSONDecodeError, ValueError:
            pass
    # Single value
    return [stream_mode_param]


# 32 `tools:<uuid>` values keep the query near 1.8 KB, under the 8 KB many
# proxies allow, and the Go core's per-event check, which tries each value,
# under 100 ns.
MAX_STREAM_NAMESPACES = 32


def parse_stream_namespaces(params: QueryParams) -> list[str]:
    """The ``namespace`` params: the conversations a run stream keeps.

    Each is a "|"-joined namespace ("" is the root graph), kept without the
    subagents it starts.
    """
    namespaces = list(dict.fromkeys(params.getlist("namespace")))
    if len(namespaces) > MAX_STREAM_NAMESPACES:
        raise HTTPException(
            status_code=422,
            detail=f"At most {MAX_STREAM_NAMESPACES} namespace values are allowed",
        )
    if any(ns and "" in ns.split("|") for ns in namespaces):
        raise HTTPException(
            status_code=422,
            detail="Invalid namespace: it has an empty segment",
        )
    return namespaces


def stream_namespace_query(params: QueryParams) -> str:
    """The ``namespace`` params as the query of a run stream's reconnect ``Location``.

    A run-creating request ignores its other query params, so they must not
    reach the join a reconnect makes.
    """
    query = urlencode([("namespace", ns) for ns in params.getlist("namespace")])
    return f"?{query}" if query else ""


def stream_namespace_kwargs(params: QueryParams) -> dict[str, list[str]]:
    """``Runs.Stream.join`` kwargs for the request's ``namespace`` params.

    Every runtime rejects a bad value, but only the Go core filters by
    namespace, so the Python in-memory runtime gets none and streams everything.
    """
    namespaces = parse_stream_namespaces(params)
    if not namespaces or not IS_POSTGRES_OR_GRPC_BACKEND:
        return {}
    return {"namespaces": namespaces}


# Type alias for stream handlers (GrpcStreamHandler or ContextQueue).
# Runs is selected at runtime, and the implementations have different
# type signatures, so we use Any for compatibility.
_StreamHandler = Any

_RunResultFallback = Callable[[], Awaitable[bytes]]

_INTERRUPT_KEY = "__interrupt__"
_INTERRUPT_TOKEN = _INTERRUPT_KEY.encode()
_STATE_MODES = (b"values", b"updates")


def _interrupts_in(chunk: bytes) -> list[Any]:
    if _INTERRUPT_TOKEN not in chunk:
        return []
    try:
        payload = meteorjson.loads(chunk)
    except meteorjson.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    interrupts = payload.get(_INTERRUPT_KEY)
    return interrupts if isinstance(interrupts, list) else []


def _thread_values_fallback(thread_id: UUID) -> _RunResultFallback:
    async def fetch_thread_values() -> bytes:
        async with connect() as conn:
            thread_iter = await Threads.get(conn, thread_id)
            try:
                row = await anext(thread_iter)
                thread = dict(row)
                if row["status"] == "error":
                    return json_dumpb({"__error__": json_loads(thread["error"])})
                if row["status"] == "interrupted":
                    # Surface every stored interrupt rather than only one per thread.
                    try:
                        interrupt_map = json_loads(thread["interrupts"])
                        interrupts: list[Any] = []
                        for interrupt_list in interrupt_map.values():
                            if isinstance(interrupt_list, list):
                                interrupts.extend(interrupt_list)
                        if interrupts:
                            return json_dumpb({_INTERRUPT_KEY: interrupts})
                    except Exception:
                        # No interrupt, but status is interrupted from a before/after block. Default back to values.
                        pass
                values = json_loads(thread["values"]) if thread["values"] else None
                return json_dumpb(values) if values else b"{}"
            except StopAsyncIteration:
                await logger.awarning(
                    f"No checkpoint found for thread {thread_id}",
                    thread_id=thread_id,
                )
                return b"{}"

    return fetch_thread_values


def _merge_feedback(body: bytes, feedback: bytes | None) -> bytes:
    """Merge feedback URLs into a JSON response body under ``__feedback__``.

    If *feedback* is ``None`` the original *body* is returned unchanged.
    """
    if feedback is None:
        return body
    result = meteorjson.loads(body)
    result["__feedback__"] = meteorjson.loads(feedback)
    return meteorjson.dumps(result)


def _merge_interrupts(chunks: list[bytes]) -> bytes:
    interrupts: list[Any] = []
    for chunk in chunks:
        interrupts.extend(_interrupts_in(chunk))

    return meteorjson.dumps({_INTERRUPT_KEY: interrupts})


class _RunResult:
    __slots__ = ("_errored", "_fallback", "_feedback", "_interrupt_chunks", "_latest")

    def __init__(self, fallback: _RunResultFallback | None) -> None:
        self._errored = False
        self._fallback = fallback
        self._feedback: bytes | None = None
        self._interrupt_chunks: list[bytes] = []
        self._latest: bytes | None = None

    def absorb(self, mode: bytes, chunk: bytes) -> None:
        if mode == b"error":
            self._latest = meteorjson.dumps({"__error__": meteorjson.Fragment(chunk)})
            self._errored = True
        elif mode == b"feedback":
            self._feedback = chunk
        elif mode in _STATE_MODES:
            self._absorb_state(mode, chunk)

    def _absorb_state(self, mode: bytes, chunk: bytes) -> None:
        if _interrupts_in(chunk):
            self._interrupt_chunks.append(chunk)
            self._latest = chunk
        elif mode == b"values":
            self._latest = chunk

    async def to_body(self) -> bytes:
        values = await self._final_values()
        if values is not None:
            return _merge_feedback(values, self._feedback)
        if self._feedback is not None:
            return meteorjson.dumps({"__feedback__": meteorjson.loads(self._feedback)})
        return b"{}"

    async def _final_values(self) -> bytes | None:
        if (interrupted := self._interrupt_values()) is not None:
            return interrupted
        if self._latest is not None:
            return self._latest
        return await self._fallback() if self._fallback is not None else None

    def _interrupt_values(self) -> bytes | None:
        if self._errored or not self._interrupt_chunks:
            return None
        if len(self._interrupt_chunks) > 1:
            return _merge_interrupts(self._interrupt_chunks)
        return self._interrupt_chunks[-1]


async def _read_ended_run(run_id: UUID, thread_id: UUID) -> Run | None:
    async with connect() as conn:
        try:
            return await fetchone(
                await Runs.get(
                    conn,
                    run_id,
                    thread_id=thread_id,
                    read_mask_paths=["status", "cancel_reason"],
                ),
            )
        except HTTPException as e:
            # A rolled-back or deleted run has no ending left to report.
            if e.status_code == 404:
                return None
            raise


async def _ended_run_error(run: Run) -> bytes | None:
    # Only a cancel leaves a run interrupted: a graph interrupt ends the
    # run as success and interrupts its thread instead.
    if run["status"] == "interrupted":
        reason = run.get("cancel_reason")
        return json_dumpb(UserInterrupt(reason) if reason else UserInterrupt())
    if run["status"] not in ("error", "timeout"):
        return None
    async with connect() as conn:
        try:
            # The run row has no error field, and the thread keeps only its latest
            # failure: it's this run's only while no later run exists.
            latest = await fetchone(
                await Runs.search(conn, run["thread_id"], limit=1, select=["run_id"]),
            )
            if latest["run_id"] != run["run_id"]:
                return None
            thread = await fetchone(
                await Threads.get(
                    conn,
                    run["thread_id"],
                    read_mask_paths=["status", "error"],
                ),
            )
        except HTTPException as e:
            # A deleted run has no ending left to report, and a user who may not
            # list the thread's runs can't be told which failure is this run's.
            if e.status_code in (403, 404):
                return None
            raise
    if thread["status"] != "error":
        return None
    return json_dumpb(json_loads(thread["error"]))


async def _join_with_outcome(
    run_id: UUID,
    *,
    thread_id: UUID,
    end: bool = False,
    **join_kwargs: Any,
) -> AsyncIterator[tuple[bytes, bytes, bytes | None]]:
    """`Runs.Stream.join`, ending with how the run ended when the join didn't say.

    A join gets no events from a run cancelled before it started, or from a run
    that ended before the join: without Last-Event-ID it replays nothing, and a
    replay has nothing left once the run's events expire. Such a join ends with
    the run's error. With `end`, a join also ends with an `end` event carrying
    the run's final status whenever that status can be read.
    """
    joined_any = ended = False
    async for event in Runs.Stream.join(run_id, thread_id=thread_id, **join_kwargs):
        if ended:
            # A resume can replay `end` after the run's row is gone, and the
            # core then reports the missing run. Keep reading instead of
            # closing: closing early would cancel an on_disconnect=cancel run
            # whose row still says running.
            continue
        ended = event[0] == b"end"
        # `metadata` only starts an attempt and a `gap` only says events are missing,
        # so a join that saw just those still needs the run's ending.
        joined_any = joined_any or event[0] not in (b"metadata", b"gap")
        yield event
    if ended or (joined_any and not end):
        return
    try:
        run = await _read_ended_run(run_id, thread_id)
        error = None if joined_any or run is None else await _ended_run_error(run)
    except Exception:
        if not end:
            raise
        # Raising would end the stream with an error event, which reads as a
        # failed run; without an ending, the client asks the run instead.
        await logger.awarning(
            "Could not read how a run ended",
            run_id=str(run_id),
            exc_info=True,
        )
        return
    if error:
        yield b"error", error, None
    if end and run is not None and run["status"] not in ("pending", "running"):
        end_data = {"run_id": run["run_id"], "status": run["status"]}
        yield b"end", json_dumpb(end_data), None


def _run_result_body(
    *,
    run_id: UUID,
    thread_id: UUID,
    sub: _StreamHandler,
    cancel_on_disconnect: bool = False,
    ignore_404: bool = False,
    fallback: _RunResultFallback | None = None,
    cancel_message: str | None = None,
) -> Callable[[], AsyncIterator[bytes]]:
    last_chunk = ValueEvent()

    async def consume() -> None:
        result = _RunResult(fallback)
        try:
            async for mode, chunk, _ in _join_with_outcome(
                run_id,
                stream_channel=sub,
                cancel_on_disconnect=cancel_on_disconnect,
                thread_id=thread_id,
                ignore_404=ignore_404,
            ):
                result.absorb(mode, chunk)

            last_chunk.set(await result.to_body())
        finally:
            await sub.__aexit__(None, None, None)

    # keep the connection open by sending whitespace every 5 seconds
    # leading whitespace will be ignored by json parsers
    async def body() -> AsyncIterator[bytes]:
        try:
            stream = asyncio.create_task(consume())
            while True:
                try:
                    if stream.done():
                        # raise stream exception if any
                        stream.result()
                    yield await asyncio.wait_for(last_chunk.wait(), timeout=5)
                    break
                except TimeoutError:
                    yield b"\n"
                except asyncio.CancelledError:
                    if cancel_message is not None:
                        stream.cancel(cancel_message)
                    else:
                        stream.cancel()
                    await stream
                    raise
        finally:
            # Make sure to always clean up the pubsub
            await sub.__aexit__(None, None, None)

    return body


@retry_db
async def create_run(request: ApiRequest):
    """Create a run."""
    thread_id = request.path_params["thread_id"]
    payload = await request.json(RunCreateStateful)

    async with connect() as conn:
        run = await create_valid_run(
            conn,
            thread_id,
            payload,
            request.headers,
            request_start_time=request.scope.get("request_start_time_ms"),
        )
    return ApiResponse(
        run,
        headers={"Content-Location": f"/threads/{thread_id}/runs/{run['run_id']}"},
    )


@retry_db
async def create_stateless_run(request: ApiRequest):
    """Create a run."""
    payload = await request.json(RunCreateStateless)

    async with connect() as conn:
        run = await create_valid_run(
            conn,
            None,
            payload,
            request.headers,
            request_start_time=request.scope.get("request_start_time_ms"),
        )
    return ApiResponse(
        run,
        headers={
            "Content-Location": f"/threads/{run['thread_id']}/runs/{run['run_id']}",
        },
    )


async def create_stateless_run_batch(request: ApiRequest):
    """Create a batch of stateless backround runs."""
    batch_payload = await request.json(RunBatchCreate)
    async with connect() as conn:
        # barrier so all queries are sent before fetching any results
        barrier = asyncio.Barrier(len(batch_payload))
        coros = [
            create_valid_run(
                conn,
                None,
                payload,
                request.headers,
                barrier,
                request_start_time=request.scope.get("request_start_time_ms"),
            )
            for payload in batch_payload
        ]
        runs = await asyncio.gather(*coros)
    return ApiResponse(list(runs))


async def stream_run(
    request: ApiRequest,
):
    """Create a run."""
    thread_id = request.path_params["thread_id"]
    payload = await request.json(RunCreateStreamingStateful)
    namespace_kwargs = stream_namespace_kwargs(request.query_params)
    on_disconnect = payload.get("on_disconnect", "continue")
    run_id = uuid7()

    sub = await Runs.Stream.subscribe(run_id, thread_id)
    try:
        async with connect() as conn:
            run = await create_valid_run(
                conn,
                thread_id,
                payload,
                request.headers,
                run_id=run_id,
                request_start_time=request.scope.get("request_start_time_ms"),
            )
    except Exception:
        # Clean up the stream handler on errors
        await sub.__aexit__(None, None, None)
        raise

    request.scope["run_id"] = str(run["run_id"])

    async def body():
        try:
            async for event, message, stream_id in _join_with_outcome(
                run["run_id"],
                thread_id=thread_id,
                end=True,
                cancel_on_disconnect=on_disconnect == "cancel",
                stream_channel=cast("_StreamHandler", sub),
                **namespace_kwargs,
            ):
                yield event, message, stream_id
        finally:
            # Clean up the stream handler
            await sub.__aexit__(None, None, None)

    return EventSourceResponse(
        body(),
        headers={
            "Location": f"/threads/{thread_id}/runs/{run['run_id']}/stream"
            + stream_namespace_query(request.query_params),
            "Content-Location": f"/threads/{thread_id}/runs/{run['run_id']}",
        },
        on_close=lambda: sub.__aexit__(None, None, None),
    )


async def stream_run_stateless(
    request: ApiRequest,
):
    """Create a stateless run."""
    payload = await request.json(RunCreateStreamingStateless)
    namespace_kwargs = stream_namespace_kwargs(request.query_params)
    payload["if_not_exists"] = "create"
    on_disconnect = payload.get("on_disconnect", "continue")
    run_id = uuid7()
    thread_id = uuid7()

    sub = await Runs.Stream.subscribe(run_id, thread_id)
    try:
        async with connect() as conn:
            run = await create_valid_run(
                conn,
                str(thread_id),
                payload,
                request.headers,
                run_id=run_id,
                request_start_time=request.scope.get("request_start_time_ms"),
                temporary=True,
            )
    except Exception:
        # Clean up the stream handler on errors
        await sub.__aexit__(None, None, None)
        raise

    request.scope["run_id"] = str(run["run_id"])

    async def body():
        try:
            async for event, message, stream_id in _join_with_outcome(
                run["run_id"],
                thread_id=run["thread_id"],
                end=True,
                ignore_404=True,
                cancel_on_disconnect=on_disconnect == "cancel",
                stream_channel=cast("_StreamHandler", sub),
                **namespace_kwargs,
            ):
                yield event, message, stream_id
        finally:
            # Clean up the stream handler
            await sub.__aexit__(None, None, None)

    return EventSourceResponse(
        body(),
        headers={
            "Location": f"/threads/{run['thread_id']}/runs/{run['run_id']}/stream"
            + stream_namespace_query(request.query_params),
            "Content-Location": f"/threads/{run['thread_id']}/runs/{run['run_id']}",
        },
        on_close=lambda: sub.__aexit__(None, None, None),
    )


@retry_db
async def wait_run(request: ApiRequest):
    """Create a run, wait for the output."""
    thread_id = request.path_params["thread_id"]
    payload = await request.json(RunCreateStreamingStateful)
    on_disconnect = payload.get("on_disconnect", "continue")
    run_id = uuid7()
    sub = await Runs.Stream.subscribe(run_id, thread_id)
    try:
        async with connect() as conn:
            run = await create_valid_run(
                conn,
                thread_id,
                payload,
                request.headers,
                run_id=run_id,
                request_start_time=request.scope.get("request_start_time_ms"),
            )
    except Exception:
        # Clean up the stream handler on errors
        await sub.__aexit__(None, None, None)
        raise

    request.scope["run_id"] = str(run["run_id"])

    body = _run_result_body(
        run_id=run["run_id"],
        thread_id=run["thread_id"],
        sub=sub,
        cancel_on_disconnect=on_disconnect == "cancel",
        fallback=_thread_values_fallback(thread_id),
    )

    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={
            "Location": f"/threads/{thread_id}/runs/{run['run_id']}/join",
            "Content-Location": f"/threads/{thread_id}/runs/{run['run_id']}",
        },
    )


@retry_db
async def wait_run_stateless(request: ApiRequest):
    """Create a stateless run, wait for the output."""
    payload = await request.json(RunCreateStreamingStateless)
    payload["if_not_exists"] = "create"
    on_disconnect = payload.get("on_disconnect", "continue")
    run_id = uuid7()
    thread_id = uuid7()

    sub = await Runs.Stream.subscribe(run_id, thread_id)
    try:
        async with connect() as conn:
            run = await create_valid_run(
                conn,
                str(thread_id),
                payload,
                request.headers,
                run_id=run_id,
                request_start_time=request.scope.get("request_start_time_ms"),
                temporary=True,
            )
    except Exception:
        # Clean up the stream handler on errors
        await sub.__aexit__(None, None, None)
        raise

    request.scope["run_id"] = str(run["run_id"])

    async def stateless_fallback() -> bytes:
        await logger.awarning(
            "No checkpoint emitted for stateless run",
            run_id=run["run_id"],
            thread_id=run["thread_id"],
        )
        return b"{}"

    body = _run_result_body(
        run_id=run["run_id"],
        thread_id=run["thread_id"],
        sub=sub,
        cancel_on_disconnect=on_disconnect == "cancel",
        ignore_404=True,
        fallback=stateless_fallback,
        cancel_message="Run stream cancelled",
    )

    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={
            "Location": f"/threads/{run['thread_id']}/runs/{run['run_id']}/join",
            "Content-Location": f"/threads/{run['thread_id']}/runs/{run['run_id']}",
        },
    )


@retry_db
async def list_runs(
    request: ApiRequest,
):
    """List all runs for a thread."""
    thread_id = request.path_params["thread_id"]
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    limit = int(request.query_params.get("limit", 10))
    offset = int(request.query_params.get("offset", 0))
    status = request.query_params.get("status")
    select = validate_select_columns(
        request.query_params.getlist("select") or None,
        RUN_FIELDS,
    )

    async with connect() as conn:
        thread, runs = await asyncio.gather(
            Threads.get(conn, thread_id, read_mask_paths=[]),
            Runs.search(
                conn,
                thread_id,
                limit=limit,
                offset=offset,
                status=status,
                select=select,
            ),
        )
    await fetchone(thread)

    # Collect runs
    runs_list = [run async for run in runs]
    return ApiResponse(runs_list)


@retry_db
async def get_run(request: ApiRequest):
    """Get a run by ID."""
    thread_id = request.path_params["thread_id"]
    run_id = request.path_params["run_id"]
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    validate_uuid(run_id, "Invalid run ID: must be a UUID")

    async with connect() as conn:
        thread, run = await asyncio.gather(
            Threads.get(conn, thread_id, read_mask_paths=[]),
            Runs.get(
                conn,
                run_id,
                thread_id=thread_id,
            ),
        )
    await fetchone(thread)
    run_dict = await fetchone(run)

    return ApiResponse(run_dict)


@retry_db
async def join_run(request: ApiRequest):
    """Wait for a run to finish."""
    thread_id = request.path_params["thread_id"]
    run_id = request.path_params["run_id"]
    cancel_on_disconnect_str = request.query_params.get("cancel_on_disconnect", "false")
    cancel_on_disconnect = cancel_on_disconnect_str.lower() in {"true", "yes", "1"}
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    validate_uuid(run_id, "Invalid run ID: must be a UUID")

    # A touch redundant, but to meet the existing signature of join, we need to throw any 404s before we enter the streaming body
    await Runs.Stream.check_run_stream_auth(run_id, thread_id)
    sub = await Runs.Stream.subscribe(run_id, thread_id)
    body = _run_result_body(
        run_id=run_id,
        thread_id=thread_id,
        sub=sub,
        cancel_on_disconnect=cancel_on_disconnect,
        fallback=_thread_values_fallback(thread_id),
    )

    # Clients reconnect to Location as-is, so it keeps the request's query.
    query = f"?{request.url.query}" if request.url.query else ""
    location = f"/threads/{thread_id}/runs/{run_id}/join{query}"

    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={
            "Location": location,
            "Content-Location": f"/threads/{thread_id}/runs/{run_id}",
        },
    )


@retry_db
async def join_run_stream(request: ApiRequest):
    """Wait for a run to finish."""
    thread_id = request.path_params["thread_id"]
    run_id = request.path_params["run_id"]
    cancel_on_disconnect_str = request.query_params.get("cancel_on_disconnect", "false")
    cancel_on_disconnect = cancel_on_disconnect_str.lower() in {"true", "yes", "1"}
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    validate_uuid(run_id, "Invalid run ID: must be a UUID")

    stream_mode = [
        mode
        for value in request.query_params.getlist("stream_mode")
        for mode in parse_stream_mode_param(value)
    ]

    join_kwargs: dict[str, Any] = dict(stream_namespace_kwargs(request.query_params))
    last_event_id = validate_stream_id(
        request.headers.get("last-event-id") or None,
        "Invalid last-event-id: must be a valid Redis stream ID",
    )
    checkpoint_id = request.query_params.get("checkpoint_id")
    # A real Last-Event-ID, sent on a reconnect, wins over checkpoint_id, which is then
    # neither validated nor used.
    if last_event_id not in (None, "-"):
        checkpoint_id = None
    elif checkpoint_id is not None:
        checkpoint_id = validate_uuid(
            checkpoint_id,
            "Invalid checkpoint_id: must be a UUID",
        )
    # A resume replays what the client missed from the stream's cache, which
    # outlives a run deleted as it ends (a stateless run), so it skips this
    # check; the join still applies the auth filters before it replays.
    if last_event_id is None:
        await Runs.Stream.check_run_stream_auth(run_id, thread_id)
    if checkpoint_id:
        # Where the checkpoint goes unused, on the in-memory runtime or a core that
        # predates it, "-" replays the whole run instead of streaming only new events.
        last_event_id = "-"
        if IS_POSTGRES_OR_GRPC_BACKEND:
            join_kwargs["checkpoint_id"] = str(checkpoint_id)
    sub = await Runs.Stream.subscribe(run_id, thread_id)

    async def body():
        try:
            async for event, message, stream_id in _join_with_outcome(
                run_id,
                thread_id=thread_id,
                end=True,
                cancel_on_disconnect=cancel_on_disconnect,
                stream_channel=cast("_StreamHandler", sub),
                stream_mode=stream_mode,
                last_event_id=last_event_id,
                **join_kwargs,
            ):
                yield event, message, stream_id
        finally:
            # Clean up the stream handler
            await sub.__aexit__(None, None, None)

    # Clients reconnect to Location as-is, so it keeps the request's query.
    query = f"?{request.url.query}" if request.url.query else ""
    location = f"/threads/{thread_id}/runs/{run_id}/stream{query}"

    return EventSourceResponse(
        body(),
        headers={
            "Location": location,
            "Content-Location": f"/threads/{thread_id}/runs/{run_id}",
        },
        on_close=lambda: sub.__aexit__(None, None, None),
    )


def _cancel_reason(
    request: ApiRequest,
    action: Literal["interrupt", "rollback"],
) -> str:
    path = "/threads/{thread_id}/runs/{run_id}/cancel"
    reason = request.query_params.get("reason")
    if reason is None:
        return f"{action} requested via POST {path}"
    if reason != "taken":
        raise HTTPException(
            status_code=422,
            detail="Invalid cancellation reason: must be 'taken'",
        )
    if action != "interrupt":
        raise HTTPException(
            status_code=422,
            detail="Cancellation reason 'taken' requires action 'interrupt'",
        )
    return f"taken: input absorbed for steering via POST {path}"


@retry_db
async def cancel_run(
    request: ApiRequest,
):
    """Cancel a run."""
    thread_id = request.path_params["thread_id"]
    run_id = request.path_params["run_id"]
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    validate_uuid(run_id, "Invalid run ID: must be a UUID")
    wait_str = request.query_params.get("wait", "false")
    wait = wait_str.lower() in {"true", "yes", "1"}
    action_str = request.query_params.get("action", "interrupt")
    action = cast(
        "Literal['interrupt', 'rollback']",
        action_str if action_str in {"interrupt", "rollback"} else "interrupt",
    )

    reason = _cancel_reason(request, action)
    sub = await Runs.Stream.subscribe(run_id, thread_id) if wait else None
    try:
        async with connect() as conn:
            await Runs.cancel(
                conn,
                [run_id],
                action=action,
                thread_id=thread_id,
                reason=reason,
            )
    except Exception:
        if sub is not None:
            await sub.__aexit__(None, None, None)
        raise
    if not wait or sub is None:
        return Response(status_code=202)

    body = _run_result_body(
        run_id=run_id,
        thread_id=thread_id,
        sub=sub,
    )

    return StreamingResponse(
        body(),
        media_type="application/json",
        headers={
            "Location": f"/threads/{thread_id}/runs/{run_id}/join",
            "Content-Location": f"/threads/{thread_id}/runs/{run_id}",
        },
    )


@retry_db
async def cancel_runs(
    request: ApiRequest,
):
    """Cancel a run."""
    if "reason" in request.query_params:
        # A batch can partly fail without reporting which runs it cancelled.
        raise HTTPException(
            status_code=422,
            detail="Cancellation reason is only supported when cancelling a single run",
        )
    body = await request.json(RunsCancel)
    status = body.get("status")
    if status:
        status = status.lower()
        if status not in ("pending", "running", "all"):
            raise HTTPException(
                status_code=422,
                detail="Invalid status: must be 'pending', 'running', or 'all'",
            )
        if body.get("thread_id") or body.get("run_ids"):
            raise HTTPException(
                status_code=422,
                detail="When providing a 'status', 'thread_id' and 'run_ids' must be omitted. "
                "The 'status' parameter cancels all runs with the given status, regardless of thread or run ID.",
            )
        run_ids = None
        thread_id = None
    else:
        thread_id = body.get("thread_id")
        run_ids = body.get("run_ids")
        validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
        for rid in run_ids:
            validate_uuid(rid, "Invalid run ID: must be a UUID")
    action_str = request.query_params.get("action", "interrupt")
    action = cast(
        "Literal['interrupt', 'rollback']",
        action_str if action_str in ("interrupt", "rollback") else "interrupt",
    )

    async with connect() as conn:
        await Runs.cancel(
            conn,
            run_ids,
            action=action,
            thread_id=thread_id,
            status=status,
            reason=f"{action} requested via POST /runs/cancel",
        )
    return Response(status_code=204)


@retry_db
async def delete_run(request: ApiRequest):
    """Delete a run by ID."""
    thread_id = request.path_params["thread_id"]
    run_id = request.path_params["run_id"]
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    validate_uuid(run_id, "Invalid run ID: must be a UUID")

    async with connect() as conn:
        rid = await Runs.delete(
            conn,
            run_id,
            thread_id=thread_id,
        )
    await fetchone(rid)
    return Response(status_code=204)


@retry_db
async def create_cron(request: ApiRequest):
    """Create a cron with new thread."""
    payload = await request.json(CronCreate)
    await validate_or_drop_webhook(payload)
    _validate_assistant_id(payload.get("assistant_id"))
    timezone = validate_timezone(payload.get("timezone"))

    enabled = payload.get("enabled", True)

    # gRPC/postgres Crons route through core-api and ignore ``conn`` (the default
    # ``connect()`` yields None there); inmem uses the yielded connection.
    async with connect() as conn:
        cron = await Crons.put(
            conn,
            thread_id=None,
            on_run_completed=payload.get("on_run_completed", "delete"),
            end_time=payload.get("end_time"),
            schedule=payload.get("schedule"),
            payload=payload,
            metadata=payload.get("metadata"),
            enabled=enabled,
            timezone=timezone,
        )
    cron_dict = await fetchone(cron)

    return ApiResponse(cron_dict)


@retry_db
async def create_thread_cron(request: ApiRequest):
    """Create a thread specific cron."""
    thread_id = request.path_params["thread_id"]
    validate_uuid(thread_id, "Invalid thread ID: must be a UUID")
    payload = await request.json(ThreadCronCreate)
    await validate_or_drop_webhook(payload)
    _validate_assistant_id(payload.get("assistant_id"))
    timezone = validate_timezone(payload.get("timezone"))

    async with connect() as conn:
        cron = await Crons.put(
            conn,
            thread_id=thread_id,
            on_run_completed=None,
            end_time=payload.get("end_time"),
            schedule=payload.get("schedule"),
            payload=payload,
            metadata=payload.get("metadata"),
            enabled=payload.get("enabled", True),
            timezone=timezone,
        )
    cron_dict = await fetchone(cron)

    return ApiResponse(cron_dict)


@retry_db
async def get_cron(request: ApiRequest) -> ApiResponse:
    """Get a cron by ID."""
    cron_id = request.path_params["cron_id"]
    validate_uuid(cron_id, "Invalid cron ID: must be a UUID")
    async with connect() as conn:
        cron = await Crons.get(conn, cron_id)
    cron_dict = await fetchone(cron)
    return ApiResponse(cron_dict)


@retry_db
async def patch_cron(request: ApiRequest):
    """Update a cron by ID."""
    cron_id = request.path_params["cron_id"]
    validate_uuid(cron_id, "Invalid cron ID: must be a UUID")

    payload = await request.json(CronPatch)
    if not payload:
        raise HTTPException(status_code=400, detail="Request body cannot be empty")
    timezone = validate_timezone(payload.get("timezone"))

    await validate_or_drop_webhook(payload)
    # The body was non-empty above, so it is empty here only when its sole field
    # was a webhook dropped because webhooks are disabled.
    if not payload:
        raise HTTPException(
            status_code=422,
            detail="Webhooks are disabled on this server, so `webhook` can't be updated",
        )

    # An explicit `end_time: null` clears the end time; an absent key leaves it unchanged.
    clear_end_time = "end_time" in payload and payload["end_time"] is None

    async with connect() as conn:
        cron = await Crons.update(
            conn,
            cron_id=cron_id,
            schedule=payload.get("schedule"),
            end_time=payload.get("end_time"),
            clear_end_time=clear_end_time,
            enabled=payload.get("enabled"),
            on_run_completed=payload.get("on_run_completed"),
            payload=payload,
            metadata=payload.get("metadata"),
            timezone=timezone,
        )
    cron_dict = await fetchone(cron)

    return ApiResponse(cron_dict)


@retry_db
async def delete_cron(request: ApiRequest):
    """Delete a cron by ID."""
    cron_id = request.path_params["cron_id"]
    validate_uuid(cron_id, "Invalid cron ID: must be a UUID")

    try:
        async with connect() as conn:
            cid = await Crons.delete(
                conn,
                cron_id=cron_id,
            )
        await fetchone(cid)
    except Exception as e:
        await logger.aexception("Failed to delete cron", cron_id=cron_id)
        raise e
    return Response(status_code=204)


@retry_db
async def search_crons(request: ApiRequest):
    """List all cron jobs for an assistant"""
    payload = await request.json(CronSearch)
    select = validate_select_columns(payload.get("select") or None, CRON_FIELDS)
    if assistant_id := payload.get("assistant_id"):
        validate_uuid(assistant_id, "Invalid assistant ID: must be a UUID")
    if thread_id := payload.get("thread_id"):
        validate_uuid(thread_id, "Invalid thread ID: must be a UUID")

    offset = int(payload.get("offset", 0))
    async with connect() as conn:
        crons_iter, next_offset = await Crons.search(
            conn,
            assistant_id=assistant_id,
            thread_id=thread_id,
            enabled=payload.get("enabled", None),
            metadata=payload.get("metadata"),
            limit=int(payload.get("limit", 10)),
            offset=offset,
            sort_by=payload.get("sort_by"),
            sort_order=payload.get("sort_order"),
            select=select,
        )
    crons, response_headers = await get_pagination_headers(
        crons_iter,
        next_offset,
        offset,
    )

    return ApiResponse(crons, headers=response_headers)


@retry_db
async def count_crons(request: ApiRequest):
    """Count cron jobs."""
    payload = await request.json(CronCountRequest)
    if assistant_id := payload.get("assistant_id"):
        validate_uuid(assistant_id, "Invalid assistant ID: must be a UUID")
    if thread_id := payload.get("thread_id"):
        validate_uuid(thread_id, "Invalid thread ID: must be a UUID")

    async with connect() as conn:
        count = await Crons.count(
            conn,
            assistant_id=assistant_id,
            thread_id=thread_id,
            metadata=payload.get("metadata"),
        )
    return ApiResponse(count)


runs_routes = [
    ApiRoute("/runs/stream", stream_run_stateless, methods=["POST"]),
    ApiRoute("/runs/wait", wait_run_stateless, methods=["POST"]),
    ApiRoute("/runs", create_stateless_run, methods=["POST"]),
    ApiRoute("/runs/batch", create_stateless_run_batch, methods=["POST"]),
    ApiRoute("/runs/cancel", cancel_runs, methods=["POST"]),
    ApiRoute("/runs/crons", create_cron, methods=["POST"]),
    ApiRoute("/runs/crons/search", search_crons, methods=["POST"]),
    ApiRoute("/runs/crons/count", count_crons, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs/{run_id}/join", join_run, methods=["GET"]),
    ApiRoute(
        "/threads/{thread_id}/runs/{run_id}/stream",
        join_run_stream,
        methods=["GET"],
    ),
    ApiRoute("/threads/{thread_id}/runs/{run_id}/cancel", cancel_run, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs/{run_id}", get_run, methods=["GET"]),
    ApiRoute("/threads/{thread_id}/runs/{run_id}", delete_run, methods=["DELETE"]),
    ApiRoute("/threads/{thread_id}/runs/stream", stream_run, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs/wait", wait_run, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs", create_run, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs/crons", create_thread_cron, methods=["POST"]),
    ApiRoute("/threads/{thread_id}/runs", list_runs, methods=["GET"]),
    ApiRoute("/runs/crons/{cron_id}", get_cron, methods=["GET"]),
    ApiRoute("/runs/crons/{cron_id}", patch_cron, methods=["PATCH"]),
    ApiRoute("/runs/crons/{cron_id}", delete_cron, methods=["DELETE"]),
]

runs_routes = [route for route in runs_routes if route is not None]
