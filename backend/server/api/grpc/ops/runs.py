"""gRPC-based runs operations."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from contextlib import asynccontextmanager
from datetime import UTC
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID

import structlog
from google.protobuf import field_mask_pb2
from google.protobuf.empty_pb2 import Empty  # ty: ignore[unresolved-import]
from grpc import StatusCode
from grpc.aio import EOF, AioRpcError
from langgraph_sdk import Auth
from starlette.exceptions import HTTPException

from server.api.asyncio import ValueEvent, create_task
from server.api.auth.custom import handle_event as auth_handle_event
from server.api.config import (
    STREAM_PUBLISH_RETRY_BACKOFF_FACTOR,
    STREAM_PUBLISH_RETRY_INITIAL_INTERVAL_SECS,
    STREAM_PUBLISH_RETRY_JITTER,
    STREAM_PUBLISH_RETRY_MAX_DURATION_SECS,
    STREAM_PUBLISH_RETRY_MAX_INTERVAL_SECS,
)
from server.api.drain import GraphDrained
from server.api.errors import UserInterrupt, UserRollback
from server.api.graph import SYSTEM_ASSISTANT_IDS
from server.api.grpc.client import get_shared_client
from server.api.grpc.ops import (
    GRPC_STATUS_TO_HTTP_STATUS,
    Authenticated,
    _filters_to_proto,
    _handle_grpc_error,
    _static_interrupt_config_from_proto,
    build_encryption_context,
    extract_encryption_context,
    grpc_error_guard,
    transform_grpc_error_event,
)
from server.api.priority_settings import (
    assign_priority_settings,
    get_priority_callback,
)
from server.api.runtime.retry import RETRIABLE_EXCEPTIONS
from server.api.serde import (
    Fragment,
    json_dumpb,
    json_dumpb_optional,
    json_loads_optional,
)
from server.api.utils import get_auth_ctx
from server.api.utils.cache import LRUCache
from server.grpc_common.conversion.config import config_from_proto
from server.grpc_common.proto import (
    core_api_pb2 as pb,
)
from server.grpc_common.proto import (
    enum_cancel_run_action_pb2 as enum_cancel_run_action,
)
from server.grpc_common.proto import (
    enum_control_signal_pb2 as enum_control_signal,
)
from server.grpc_common.proto import (
    enum_multitask_strategy_pb2 as enum_multitask_strategy,
)
from server.grpc_common.proto import (
    enum_run_status_pb2 as enum_run_status,
)
from server.grpc_common.proto import (
    enum_stream_mode_pb2 as enum_stream_mode,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from datetime import datetime

    from server.api.grpc.client import GrpcClient
    from server.api.priority_settings import PriorityCallback
    from server.api.schema import (
        IfNotExists,
        MetadataInput,
        MultitaskStrategy,
        PoolStats,
        QueueStats,
        Run,
        RunCancelProgress,
        RunKwargs,
        RunSelectField,
        RunStatus,
    )


RUN_STATUS_TO_PB = {
    "pending": enum_run_status.pending,
    "running": enum_run_status.running,
    "error": enum_run_status.error,
    "success": enum_run_status.success,
    "timeout": enum_run_status.timeout,
    "interrupted": enum_run_status.interrupted,
    # This is a pseudo-status that is not exposed to the user
    # but is used internally to indicate a rollback.
    # We should never return it from the API, as it should never be persisted.
    "rollback": enum_run_status.rollback,
}

RUN_STATUS_FROM_PB = {v: k for k, v in RUN_STATUS_TO_PB.items()}

# Threads this process has seen with priority settings. Settings never change once written,
# so a run on one of these threads needs no read before its create. A deleted thread's id
# can come back as a thread without settings: deletes in this process clear their entries,
# and entries expire so the rest (other replicas, core's TTL sweep, a run that read the
# thread before its delete) age out.
_THREADS_WITH_PRIORITY_SETTINGS: LRUCache[bool] = LRUCache(max_size=10_000, ttl=5 * 60)


async def forget_deleted_thread(thread_id: str) -> None:
    """Clears a deleted thread, by its canonical id, from the threads with settings."""
    # LRUCache has no delete: rewritten with a zero TTL, the entry expires at its next read.
    # A thread this process never cached gets no entry, which would push out a live one.
    if await _THREADS_WITH_PRIORITY_SETTINGS.get(thread_id):
        _THREADS_WITH_PRIORITY_SETTINGS.set(thread_id, True, ttl=0)


def forget_all_threads() -> None:
    """Clears the threads with settings, for a delete whose thread ids core doesn't return."""
    _THREADS_WITH_PRIORITY_SETTINGS.clear()


CANCEL_STATUS_TO_PB = {
    "pending": pb.CancelRunStatus.CANCEL_RUN_STATUS_PENDING,
    "running": pb.CancelRunStatus.CANCEL_RUN_STATUS_RUNNING,
    "all": pb.CancelRunStatus.CANCEL_RUN_STATUS_ALL,
}


def _map_run_status(status: RunStatus | None) -> enum_run_status.RunStatus | None:
    """Map string status to protobuf enum."""
    return None if status is None else RUN_STATUS_TO_PB.get(status)


MULTITASK_STRATEGY_TO_PB = {
    "reject": enum_multitask_strategy.reject,
    "interrupt": enum_multitask_strategy.interrupt,
    "rollback": enum_multitask_strategy.rollback,
    "enqueue": enum_multitask_strategy.enqueue,
}

MULTITASK_STRATEGY_FROM_PB = {v: k for k, v in MULTITASK_STRATEGY_TO_PB.items()}

STREAM_MODE_TO_PB = {
    "unknown": enum_stream_mode.unknown,
    "values": enum_stream_mode.values,
    "updates": enum_stream_mode.updates,
    "checkpoints": enum_stream_mode.checkpoints,
    "tasks": enum_stream_mode.tasks,
    "debug": enum_stream_mode.debug,
    "messages": enum_stream_mode.messages,
    "custom": enum_stream_mode.custom,
    "events": enum_stream_mode.events,
    "messages-tuple": enum_stream_mode.messages_tuple,
    "tools": enum_stream_mode.tools,
    "lifecycle": enum_stream_mode.lifecycle,
}

STREAM_MODE_FROM_PB = {
    **{v: k for k, v in STREAM_MODE_TO_PB.items()},
    # This isn't actually a valid stream mode (it's just a placeholder
    # in the protobuf definition), so if we receive it from the gRPC
    # server for some reason, we should suppress it to avoid exposing it
    # to the user.
    enum_stream_mode.unknown: None,
}


logger = structlog.stdlib.get_logger(__name__)


class GrpcRetryableException(Exception):
    """Exception indicating a gRPC error that should trigger a run retry."""

    pass


class StreamPublishException(Exception):
    """Exception raised when stream event publish fails."""

    def __init__(self, status_code: int, detail: str | None = None) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"stream publish failed ({status_code}): {detail}")


GRPC_RETRIABLE_STATUS_CODES = (
    StatusCode.UNAVAILABLE,
    StatusCode.DEADLINE_EXCEEDED,
)

PUBLISH_RETRIABLE_STATUS_CODES = frozenset(
    {
        StatusCode.CANCELLED,
        StatusCode.UNAVAILABLE,
        StatusCode.DEADLINE_EXCEEDED,
        StatusCode.RESOURCE_EXHAUSTED,
        StatusCode.ABORTED,
        StatusCode.INTERNAL,
    },
)


def _raise_stream_publish_exception(error: AioRpcError) -> None:
    http_status = GRPC_STATUS_TO_HTTP_STATUS.get(
        error.code(),
        HTTPStatus.INTERNAL_SERVER_ERROR,
    )
    detail = str(error.details() or "") or None
    raise StreamPublishException(
        status_code=int(http_status),
        detail=detail,
    ) from error


class GrpcStreamHandler:
    """Handler for a run stream (lifecycle: subscribe -> join -> close)."""

    def __init__(self, run_id: UUID, thread_id: UUID):
        self.run_id = run_id
        self.thread_id = thread_id
        self._stream = None
        self._closed = False

    async def start(self) -> None:
        """Open the bidirectional stream and send a subscribe request."""
        if self._stream is not None:
            return

        client = await get_shared_client()
        self._stream = client.runs.Stream()

        subscribe_msg = pb.StreamRunClientMessage(
            subscribe=pb.SubscribeRunRequest(
                thread_id=pb.UUID(value=str(self.thread_id)),
                run_id=pb.UUID(value=str(self.run_id)),
            ),
        )
        await self._stream.write(subscribe_msg)

        # Wait for subscription confirmation
        subscribed_event = await self._stream.read()
        if subscribed_event.event_type == "control":
            control_signal = subscribed_event.message.decode("utf-8")
            if control_signal == "subscribed":
                await logger.adebug(
                    "Subscription confirmed",
                    run_id=self.run_id,
                    thread_id=self.thread_id,
                )
            else:
                await logger.awarning(
                    "Unexpected control signal during subscription",
                    run_id=self.run_id,
                    thread_id=self.thread_id,
                    signal=control_signal,
                )
        else:
            await logger.awarning(
                "Unexpected event type during subscription",
                run_id=self.run_id,
                thread_id=self.thread_id,
                event_type=subscribed_event.event_type,
            )

    async def join(
        self,
        *,
        auth_filters: list[pb.AuthFilter],
        stream_modes: list[str] | None = None,
        ignore_run_not_found: bool = False,
        cancel_on_disconnect: bool = False,
        last_event_id: str | None = None,
        namespaces: list[str] | None = None,
        checkpoint_id: str | None = None,
    ):
        """Send JoinRunRequest and yield events.

        Yields tuples of (event_bytes, message_bytes, stream_id_bytes|None).
        """
        if self._stream is None:
            raise RuntimeError("Stream not started. Call start() first.")
        if self._closed:
            raise RuntimeError("Stream already closed.")

        join_kwargs: dict[str, Any] = {
            "filters": auth_filters if auth_filters else [],
            "ignore_run_not_found": ignore_run_not_found,
            "cancel_on_disconnect": cancel_on_disconnect,
        }
        if stream_modes:
            join_kwargs["stream_modes"] = stream_modes
        if last_event_id is not None:
            join_kwargs["last_event_id"] = last_event_id
        if namespaces:
            join_kwargs["namespaces"] = namespaces
        if checkpoint_id is not None:
            join_kwargs["checkpoint_id"] = checkpoint_id

        # Send JoinRunRequest
        join_msg = pb.StreamRunClientMessage(join=pb.JoinRunRequest(**join_kwargs))
        await self._stream.write(join_msg)

        # Half-close: signal we're done sending client messages.
        # Required for bidirectional streaming so the server knows to stop
        # waiting for more messages and can begin its shutdown sequence.
        await self._stream.done_writing()

        # Yield events from the stream using read() instead of async iteration
        # (cannot mix read() from start() with async for)
        while True:
            event = await self._stream.read()
            # read() returns EOF when stream ends
            if event == EOF:
                break

            # Convert protobuf StreamEvent to tuple format
            event_bytes = event.event_type.encode("utf-8")
            message_bytes = event.message
            stream_id_bytes = (
                event.stream_id.encode("utf-8") if event.HasField("stream_id") else None
            )

            # Transform error events from gRPC format to older Python format
            if event.event_type == "error":
                message_bytes = transform_grpc_error_event(message_bytes)

            yield (event_bytes, message_bytes, stream_id_bytes)

    async def close(self) -> None:
        """Close the stream and clean up resources."""
        if self._closed:
            return
        self._closed = True
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.cancel()
            self._stream = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()


async def _cancel_dropped_join(
    run_id: UUID,
    thread_id: UUID,
    ctx: Any,
    filters: list[pb.AuthFilter] | None,
) -> None:
    try:
        async with asyncio.timeout(10):
            # Same filters and reason as the core's own cancel when a joined stream drops.
            # No filters means the drop interrupted the stream's own read check.
            if filters is None:
                filters = await Runs.Stream.handle_event(
                    ctx,
                    "read",
                    Auth.types.ThreadsRead(run_id=run_id, thread_id=thread_id),
                )
            client = await get_shared_client()
            try:
                await client.runs.Cancel(
                    pb.CancelRunRequest(
                        filters=filters,
                        action=enum_cancel_run_action.interrupt,
                        reason="client disconnected from the run stream (on_disconnect=cancel)",
                        run_ids=pb.CancelRunIdsTarget(
                            thread_id=pb.UUID(value=str(thread_id)),
                            run_ids=[pb.UUID(value=str(run_id))],
                        ),
                    ),
                )
            except AioRpcError as e:
                if e.code() != StatusCode.NOT_FOUND:
                    raise
    except TimeoutError:
        await logger.awarning(
            "Timed out trying to cancel run on disconnect; investigate whether the run is still running",
            run_id=run_id,
            thread_id=thread_id,
            timeout_seconds=10,
        )
        raise


def _map_multitask_strategy(
    strategy: MultitaskStrategy | None,
) -> enum_multitask_strategy.MultitaskStrategy | None:
    """Map string multitask strategy to protobuf enum."""
    return None if strategy is None else MULTITASK_STRATEGY_TO_PB.get(strategy)


def _map_if_not_exists(
    if_not_exists: IfNotExists | None,
) -> pb.CreateRunBehavior | None:
    """Map if_not_exists string to protobuf enum."""
    if if_not_exists is None:
        return None
    return (
        pb.CreateRunBehavior.CREATE_THREAD_IF_THREAD_NOT_EXISTS
        if if_not_exists == "create"
        else pb.CreateRunBehavior.REJECT_RUN_IF_THREAD_NOT_EXISTS
    )


def _map_stream_modes(
    stream_mode: list[str] | None,
) -> list[enum_stream_mode.StreamMode]:
    """Map stream mode string(s) to protobuf enum list (filtering invalid modes)."""
    if stream_mode is None:
        return []

    result = []
    for mode in stream_mode:
        proto_mode = STREAM_MODE_TO_PB.get(mode)
        if proto_mode is None:
            sanitized = str(mode)[:50] + ("..." if len(str(mode)) > 50 else "")
            logger.error("Got invalid stream mode '%s', ignoring", sanitized)
        else:
            result.append(proto_mode)

    return result


def _raw_or_loads(raw: bytes, *, raw_fields: bool) -> Any:
    """Return raw JSON bytes as a Fragment or decode them, mapping empty bytes to None."""
    if not raw:
        return None
    return Fragment(raw) if raw_fields else json_loads_optional(raw)


def proto_to_run(proto_run: pb.Run, *, raw_fields: bool = False) -> Run:
    """Convert protobuf Run to dictionary format.

    With ``raw_fields``, JSON fields (``metadata``, and ``kwargs``'s ``input``,
    ``context``, and ``command``) stay undecoded ``Fragment`` bytes for direct
    HTTP response serialization.
    """
    return {
        "run_id": UUID(proto_run.run_id.value) if proto_run.HasField("run_id") else None,
        "thread_id": UUID(proto_run.thread_id.value) if proto_run.HasField("thread_id") else None,
        "assistant_id": UUID(proto_run.assistant_id.value)
        if proto_run.HasField("assistant_id")
        else None,
        "created_at": proto_run.created_at.ToDatetime(tzinfo=UTC)
        if proto_run.HasField("created_at")
        else None,
        "updated_at": proto_run.updated_at.ToDatetime(tzinfo=UTC)
        if proto_run.HasField("updated_at")
        else None,
        "status": RUN_STATUS_FROM_PB.get(proto_run.status, "pending"),
        "metadata": (
            (
                Fragment(proto_run.metadata.value)
                if raw_fields
                else json_loads_optional(proto_run.metadata.value)
            )
            if proto_run.HasField("metadata") and proto_run.metadata.value
            else {}
        ),
        "kwargs": _proto_kwargs_to_dict(proto_run.kwargs, raw_fields=raw_fields)
        if proto_run.HasField("kwargs")
        # A read mask without kwargs leaves them empty.
        else cast("RunKwargs", {}),
        "multitask_strategy": MULTITASK_STRATEGY_FROM_PB.get(
            proto_run.multitask_strategy,
        ),
        "langsmith_session_name": proto_run.langsmith_session_name
        if proto_run.HasField("langsmith_session_name")
        else None,
        "cancel_reason": proto_run.cancel_reason if proto_run.HasField("cancel_reason") else None,
        "priority": proto_run.priority,
        "refused_resume": proto_run.refused_resume,
    }


def _proto_kwargs_to_dict(kwargs: pb.RunKwargs, *, raw_fields: bool = False) -> dict:
    """Convert protobuf RunKwargs to dictionary format."""
    result: dict = {
        "input": _raw_or_loads(kwargs.input_json, raw_fields=raw_fields)
        if kwargs.HasField("input_json")
        else None,
        "config": dict(config_from_proto(kwargs.config)) if kwargs.HasField("config") else None,
        "context": _raw_or_loads(kwargs.context_json, raw_fields=raw_fields)
        if kwargs.HasField("context_json")
        else None,
        "command": _raw_or_loads(kwargs.command_json, raw_fields=raw_fields)
        if kwargs.HasField("command_json")
        else None,
        "stream_mode": [STREAM_MODE_FROM_PB.get(mode) for mode in kwargs.stream_mode]
        if kwargs.stream_mode
        else None,
        "interrupt_before": _static_interrupt_config_from_proto(kwargs.interrupt_before)
        if kwargs.HasField("interrupt_before")
        else None,
        "interrupt_after": _static_interrupt_config_from_proto(kwargs.interrupt_after)
        if kwargs.HasField("interrupt_after")
        else None,
        "webhook": kwargs.webhook if kwargs.HasField("webhook") else None,
        "feedback_keys": list(kwargs.feedback_keys) if kwargs.feedback_keys else None,
        "temporary": kwargs.temporary if kwargs.HasField("temporary") else False,
        "subgraphs": kwargs.subgraphs if kwargs.HasField("subgraphs") else False,
        "resumable": kwargs.resumable if kwargs.HasField("resumable") else False,
        "checkpoint_during": kwargs.checkpoint_during
        if kwargs.HasField("checkpoint_during")
        else True,
        "durability": kwargs.durability if kwargs.HasField("durability") else None,
    }
    if kwargs.HasField("strict_resume") and kwargs.strict_resume:
        result["strict_resume"] = True
    return result


def _filter_run_fields(run: Run, select: list[RunSelectField] | None) -> dict[str, Any]:
    """Filter run fields based on select list.

    Returns the original run if no fields are provided."""
    if not select:
        return run
    return {field: run[field] for field in select if field in run}


def _thread_metadata_after_run(
    stored: dict | None,
    assistant: pb.Assistant,
    metadata: dict,
    kwargs: dict,
) -> dict:
    """The thread's metadata as the run leaves it. stored is the thread's metadata, or
    None when the run creates the thread.

    This copies core's mergeThreadMetadata (core/internal/persistence/repos/runs_repo.go),
    which builds the same map inside the create. The priority callback runs before the
    create, so the map is built here too. Change both together: if they differ, the
    callback sets a thread's priority from metadata the thread doesn't hold. Order
    matters: on a new thread the config's metadata wins over the run's, and the ids win
    over both.
    """
    ids = {"graph_id": assistant.graph_id, "assistant_id": assistant.assistant_id}
    if stored is not None:
        return {**stored, **ids}
    config_metadata = (kwargs.get("config") or {}).get("metadata") or {}
    return {**ids, **metadata, **config_metadata, **ids}


async def _priority_settings_for_first_run(
    client: GrpcClient,
    callback: PriorityCallback,
    *,
    thread_id: UUID | None,
    if_not_exists: IfNotExists,
    assistant_id: UUID,
    thread_filters: list[pb.AuthFilter] | None,
    assistant_filters: list[pb.AuthFilter],
    metadata: dict,
    kwargs: dict,
) -> pb.PrioritySettings | None:
    """The priority callback's result for a run whose thread has no settings yet.

    None when the thread has settings, which every later run takes, or when core will
    reject the run because its thread or assistant doesn't exist.
    """
    stored_metadata = None
    if thread_id is not None:
        key = str(thread_id)
        if await _THREADS_WITH_PRIORITY_SETTINGS.get(key):
            return None
        try:
            thread = await client.threads.Get(
                pb.GetThreadRequest(
                    thread_id=pb.UUID(value=key),
                    filters=thread_filters,
                    read_mask=field_mask_pb2.FieldMask(paths=["metadata"]),
                ),
            )
        except AioRpcError as e:
            if e.code() != StatusCode.NOT_FOUND:
                raise
            if if_not_exists != "create":
                return None
        else:
            if thread.HasField("priority"):
                _THREADS_WITH_PRIORITY_SETTINGS.set(key, True)
                return None
            stored_metadata = json_loads_optional(thread.metadata.value) or {}

    try:
        assistant = await client.assistants.Get(
            pb.GetAssistantRequest(
                assistant_id=str(assistant_id),
                filters=assistant_filters,
            ),
        )
    except AioRpcError as e:
        if e.code() != StatusCode.NOT_FOUND:
            raise
        return None
    settings = await assign_priority_settings(
        callback,
        thread_id=str(thread_id) if thread_id is not None else None,
        thread_metadata=_thread_metadata_after_run(
            stored_metadata,
            assistant,
            metadata,
            kwargs,
        ),
        assistant_id=assistant.assistant_id,
        graph_id=assistant.graph_id,
        assistant_metadata=json_loads_optional(assistant.metadata_json) or {},
        run_metadata=metadata,
        run_kwargs=kwargs,
    )
    return pb.PrioritySettings(
        priority=settings["priority"],
        fairness_group=settings["fairness_group"],
    )


@grpc_error_guard
class Runs(Authenticated):
    """gRPC-based runs operations."""

    # Auth for runs is applied at the thread level.
    resource = "threads"

    @staticmethod
    async def search(
        conn,  # Not used in gRPC implementation
        thread_id: UUID,
        *,
        limit: int = 10,
        offset: int = 0,
        status: RunStatus | None = None,
        select: list[RunSelectField] | None = None,
        before: tuple[datetime, UUID] | None = None,
        ctx: Any = None,
        auth_filters: list[pb.AuthFilter] | None = None,
        raw_fields: bool = False,
    ) -> AsyncIterator[Run]:
        """List a thread's runs, newest first with ties broken by the larger run_id.

        ``before`` is the ``(created_at, run_id)`` of the last run already read;
        only runs after it in that order are returned. It can't be combined
        with a nonzero ``offset``.

        ``auth_filters`` comes from a ``threads.read`` check the caller already
        ran; with ``None``, the ``threads.search`` handler runs here.

        ``raw_fields`` returns JSON fields undecoded as ``Fragment`` values for
        callers relaying the response directly.
        """
        if auth_filters is None:
            auth_filters = await Runs.handle_event(
                ctx,
                "search",
                Auth.types.ThreadsSearch(thread_id=thread_id, metadata={}),
            )

        request_kwargs: dict[str, Any] = {
            "filters": auth_filters,
            "thread_id": pb.UUID(value=str(thread_id)),
            "limit": limit,
            "offset": offset,
        }

        mapped_status = _map_run_status(status)
        if mapped_status is not None:
            request_kwargs["status"] = mapped_status

        if select:
            request_kwargs["select"] = select

        if before is not None:
            created_at, run_id = before
            request_kwargs["before"] = pb.RunSearchCursor(
                created_at=created_at,
                run_id=pb.UUID(value=str(run_id)),
            )

        client = await get_shared_client()
        response = await client.runs.Search(pb.SearchRunsRequest(**request_kwargs))

        runs = [proto_to_run(run, raw_fields=raw_fields) for run in response.runs]

        async def generate_results():
            for run in runs:
                yield _filter_run_fields(run, select)

        return generate_results()

    @staticmethod
    async def count(
        *,
        thread_id: UUID | str,
        statuses: list[str] | None = None,
    ) -> int:
        """Count runs matching criteria.

        This is an internal method with no auth - used for checking
        if a thread has pending/running runs.

        Args:
            thread_id: Thread ID to count runs for
            statuses: Optional list of statuses to filter by (e.g., ["pending", "running"])

        Returns:
            Count of matching runs
        """
        request = pb.CountRunsRequest(
            thread_id=pb.UUID(value=str(thread_id)),
            statuses=statuses or [],
        )

        client = await get_shared_client()
        response = await client.runs.Count(request)

        return int(response.count)

    @staticmethod
    async def get(
        conn,  # Not used in gRPC implementation
        run_id: UUID,
        *,
        thread_id: UUID,
        ctx: Any = None,
        read_mask_paths: list[str] | None = None,
        auth_filters: list[pb.AuthFilter] | None = None,
        raw_fields: bool = False,
    ) -> AsyncIterator[Run]:
        """Get a run by ID.

        Args:
            read_mask_paths: When set, "metadata" and "kwargs" are read only if
                listed, and every other field always is; omitting "kwargs" skips
                the run's input. None reads every field.
            auth_filters: From a ``threads.read`` check the caller already ran;
                with None, the read handler runs here.
            raw_fields: When True, return JSON fields undecoded as ``Fragment``
                values for callers relaying the response directly.
        """
        if auth_filters is None:
            auth_filters = await Runs.handle_event(
                ctx,
                "read",
                Auth.types.ThreadsRead(run_id=run_id, thread_id=thread_id),
            )

        read_mask = (
            field_mask_pb2.FieldMask(paths=read_mask_paths) if read_mask_paths is not None else None
        )
        request = pb.GetRunRequest(
            run_id=pb.UUID(value=str(run_id)),
            thread_id=pb.UUID(value=str(thread_id)),
            filters=auth_filters,
            read_mask=read_mask,
        )

        client = await get_shared_client()
        response = await client.runs.Get(request)

        run = proto_to_run(response, raw_fields=raw_fields)

        async def generate_result():
            yield run

        return generate_result()

    @staticmethod
    async def delete(
        conn,  # Not used in gRPC implementation
        run_id: UUID,
        *,
        thread_id: UUID,
        ctx: Any = None,
    ) -> AsyncIterator[UUID]:
        """Delete a run by ID."""
        auth_filters = await Runs.handle_event(
            ctx,
            "delete",
            Auth.types.ThreadsDelete(run_id=run_id, thread_id=thread_id),
        )

        request = pb.DeleteRunRequest(
            run_id=pb.UUID(value=str(run_id)),
            thread_id=pb.UUID(value=str(thread_id)),
            filters=auth_filters,
        )

        client = await get_shared_client()
        response = await client.runs.Delete(request)

        deleted_id = UUID(response.value)

        async def generate_result():
            yield deleted_id

        return generate_result()

    @staticmethod
    async def put(
        conn,  # Not used in gRPC implementation
        assistant_id: UUID,
        kwargs: dict,
        *,
        thread_id: UUID | None = None,
        user_id: str | None = None,
        run_id: UUID | None = None,
        status: RunStatus | None = "pending",
        metadata: MetadataInput,
        prevent_insert_if_inflight: bool,
        multitask_strategy: MultitaskStrategy = "reject",
        if_not_exists: IfNotExists = "reject",
        after_seconds: int = 0,
        ctx: Any = None,
        langsmith_session_name: str | None = None,
    ) -> AsyncIterator[Run]:
        """Create a run."""
        metadata = metadata or {}
        kwargs = kwargs or {}
        temporary = kwargs.get("temporary", False)

        create_run_value = Auth.types.RunsCreate(
            thread_id=None if temporary else thread_id,
            assistant_id=assistant_id,
            run_id=run_id,
            status=status,
            metadata=metadata,
            prevent_insert_if_inflight=prevent_insert_if_inflight,
            multitask_strategy=multitask_strategy,
            if_not_exists=if_not_exists,
            after_seconds=after_seconds,
            kwargs=kwargs,
        )
        auth_filters = await Runs.handle_event(
            ctx,
            "create_run",
            create_run_value,
        )
        # Automatically enforce assistant ownership for non-system assistants
        # by calling the user's assistant read auth handler.
        assistant_auth_filters: list[pb.AuthFilter] = []
        if str(assistant_id) not in SYSTEM_ASSISTANT_IDS:
            ctx_ = ctx or get_auth_ctx()
            if ctx_ is not None:
                auth_ctx = Auth.types.AuthContext(
                    resource="assistants",
                    action="read",
                    user=ctx_.user,
                    permissions=ctx_.permissions,
                )
                read_value = Auth.types.AssistantsRead(assistant_id=str(assistant_id))
                raw = await auth_handle_event(auth_ctx, read_value)
                if raw:
                    assistant_auth_filters = _filters_to_proto(raw)

        kwargs_json_bytes = json_dumpb(kwargs)
        request_kwargs: dict[str, Any] = {
            "assistant_id": pb.UUID(value=str(assistant_id)),
            "kwargs_json": kwargs_json_bytes,
            "thread_filters": auth_filters,
            "assistant_filters": assistant_auth_filters,
        }

        if thread_id is not None:
            request_kwargs["thread_id"] = pb.UUID(value=str(thread_id))
        if user_id is not None:
            request_kwargs["user_id"] = user_id
        if run_id is not None:
            request_kwargs["run_id"] = pb.UUID(value=str(run_id))

        mapped_status = _map_run_status(status)
        if mapped_status is not None:
            request_kwargs["status"] = mapped_status
        if metadata:
            request_kwargs["metadata_json"] = json_dumpb_optional(metadata)
        if prevent_insert_if_inflight:
            request_kwargs["prevent_insert_if_inflight"] = prevent_insert_if_inflight

        mapped_strategy = _map_multitask_strategy(multitask_strategy)
        if mapped_strategy is not None:
            request_kwargs["multitask_strategy"] = mapped_strategy

        mapped_if_not_exists = _map_if_not_exists(if_not_exists)
        if mapped_if_not_exists is not None:
            request_kwargs["if_not_exists"] = mapped_if_not_exists

        if after_seconds > 0:
            request_kwargs["after_seconds"] = int(after_seconds)

        if langsmith_session_name is not None:
            request_kwargs["langsmith_session_name"] = langsmith_session_name

        # Build encryption context for Go layer
        enc_ctx = build_encryption_context("run")
        if enc_ctx is not None:
            request_kwargs["encryption_context"] = enc_ctx

        client = await get_shared_client()
        priority_callback = get_priority_callback()
        settings = None
        if priority_callback is not None:
            request_kwargs["priority_callback"] = True
            settings = await _priority_settings_for_first_run(
                client,
                priority_callback,
                thread_id=thread_id,
                if_not_exists=if_not_exists,
                assistant_id=assistant_id,
                thread_filters=auth_filters,
                assistant_filters=assistant_auth_filters,
                metadata=metadata,
                kwargs=kwargs,
            )
            if settings is not None:
                request_kwargs["priority_settings"] = settings

        response = await client.runs.Create(pb.CreateRunRequest(**request_kwargs))
        if (
            settings is not None
            and thread_id is not None
            and response.runs[0].run_id.value == str(run_id)
        ):
            # Core created this run, so it wrote these settings on the thread, or kept a
            # concurrent first run's. An answer with only the thread's in-flight runs
            # comes before the write.
            _THREADS_WITH_PRIORITY_SETTINGS.set(str(thread_id), True)

        async def generate_result():
            for run in response.runs:
                yield proto_to_run(run)

        return generate_result()

    @staticmethod
    async def cancel(
        conn,  # Not used in gRPC implementation
        run_ids: Sequence[UUID] | None = None,
        *,
        action: Literal["interrupt", "rollback"] = "interrupt",
        thread_id: UUID | None = None,
        status: Literal["pending", "running", "all"] | None = None,
        ctx: Any = None,
        reason: str | None = None,
    ) -> None:
        """Cancel runs.

        Must provide either:
        1) thread_id + run_ids, or
        2) a status (pending, running, all).

        `reason` is a server-generated explanation (never user input) that is
        delivered to the worker and surfaces in the UserInterrupt message.
        """
        if status is not None:
            if thread_id is not None or run_ids is not None:
                raise HTTPException(
                    status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                    detail="Cannot specify 'thread_id' or 'run_ids' when using 'status'",
                )
        elif thread_id is None or run_ids is None:
            raise HTTPException(
                status_code=HTTPStatus.UNPROCESSABLE_ENTITY,
                detail="Please provide a thread_id and run_ids, or a status to cancel",
            )

        auth_filters = await Runs.handle_event(
            ctx,
            "update",
            Auth.types.ThreadsUpdate(
                thread_id=thread_id,
                action=action,
                metadata={"run_ids": run_ids, "status": status},
            ),
        )

        action_enum = (
            enum_cancel_run_action.rollback
            if action == "rollback"
            else enum_cancel_run_action.interrupt
        )

        request_kwargs: dict[str, Any] = {
            "filters": auth_filters,
            "action": action_enum,
        }
        if reason:
            request_kwargs["reason"] = reason

        if status is not None:
            request_kwargs["status"] = pb.CancelStatusTarget(
                status=CANCEL_STATUS_TO_PB[status],
            )
        else:
            request_kwargs["run_ids"] = pb.CancelRunIdsTarget(
                thread_id=pb.UUID(value=str(thread_id)),
                run_ids=[pb.UUID(value=str(rid)) for rid in run_ids],
            )

        client = await get_shared_client()
        await client.runs.Cancel(pb.CancelRunRequest(**request_kwargs))

    @staticmethod
    async def cancel_accepted_before(
        conn,
        accepted_before: datetime,
        *,
        reason: str,
    ) -> RunCancelProgress:
        """Applies no auth filters, so only the operator route may call it."""
        client = await get_shared_client()
        response = await client.runs.CancelAcceptedBefore(
            pb.CancelAcceptedBeforeRequest(
                accepted_before=accepted_before,
                reason=reason,
            ),
        )
        return {
            "not_yet_reached": response.not_yet_reached,
            "finishing": response.finishing,
        }

    @staticmethod
    async def stats(conn) -> QueueStats:
        """Get queue statistics (not exposed via API, no auth)."""
        client = await get_shared_client()
        response = await client.runs.Stats(Empty())

        stats: QueueStats = {
            "n_pending": response.n_pending,
            "n_running": response.n_running,
            "pending_runs_wait_time_max_secs": (
                response.pending_runs_wait_time_max_secs
                if response.HasField("pending_runs_wait_time_max_secs")
                else None
            ),
            "pending_runs_wait_time_med_secs": (
                response.pending_runs_wait_time_med_secs
                if response.HasField("pending_runs_wait_time_med_secs")
                else None
            ),
            "pending_unblocked_runs_wait_time_max_secs": (
                response.pending_unblocked_runs_wait_time_max_secs
                if response.HasField("pending_unblocked_runs_wait_time_max_secs")
                else None
            ),
        }
        # Core lists levels only on a deployment with a priority callback, the one source
        # of levels; a deployment without one reports no per-level metrics.
        if response.by_priority:
            stats["by_priority"] = [
                {
                    "priority": level.priority,
                    "n_startable": level.n_startable,
                    "startable_runs_wait_time_max_secs": (
                        level.startable_runs_wait_time_max_secs
                        if level.HasField("startable_runs_wait_time_max_secs")
                        else None
                    ),
                    "startable_runs_wait_time_med_secs": (
                        level.startable_runs_wait_time_med_secs
                        if level.HasField("startable_runs_wait_time_med_secs")
                        else None
                    ),
                    "n_running": level.n_running,
                }
                for level in response.by_priority
            ]
        return stats

    @staticmethod
    @grpc_error_guard
    async def pool_stats() -> PoolStats:
        """Get connection pool stats from the Core API (Go) for metrics aggregation."""
        client = await get_shared_client()
        response = await client.runs.PoolStats(Empty())
        out = {}
        if response.HasField("postgres"):
            p = response.postgres
            out["postgres"] = {
                "pool_max": p.pool_max,
                "pool_size": p.pool_size,
                "pool_available": p.pool_available,
                "requests_queued": p.requests_queued,
                "requests_errors": p.requests_errors,
            }
        if response.HasField("redis"):
            r = response.redis
            redis_stats: dict[str, int] = {
                "idle_connections": r.idle_connections,
                "in_use_connections": r.in_use_connections,
            }
            # Cluster omits max — proto3 zero is indistinguishable from unset.
            if r.max_connections:
                redis_stats["max_connections"] = r.max_connections
            out["redis"] = redis_stats
        return out

    @staticmethod
    async def set_status(
        conn,  # Not used in gRPC implementation
        run_id: UUID,
        status: RunStatus,
    ) -> None:
        """Set the status of a run (not exposed via API, no auth)."""
        mapped_status = _map_run_status(status)
        if mapped_status is None:
            return

        request = pb.SetRunStatusRequest(
            run_id=pb.UUID(value=str(run_id)),
            status=mapped_status,
        )

        client = await get_shared_client()
        await client.runs.SetStatus(request)

    @staticmethod
    async def sweep() -> list[UUID]:
        """Sweep runs that have been in running state for too long (not exposed via API, no auth)."""
        client = await get_shared_client()
        response = await client.runs.Sweep(Empty())

        return [UUID(uuid_pb.value) for uuid_pb in response.run_ids]

    @staticmethod
    async def _mark_done(run_id: UUID, thread_id: UUID, resumable: bool) -> None:
        """Mark a run as done by signaling control and publishing to stream.

        Internal method used by workers. Not exposed via API, no auth.
        """
        request = pb.MarkRunDoneRequest(
            run_id=pb.UUID(value=str(run_id)),
            thread_id=pb.UUID(value=str(thread_id)),
            resumable=resumable,
        )

        client = await get_shared_client()
        await client.runs.MarkDone(request)

    @staticmethod
    async def next(
        wait: bool,
        limit: int = 1,
    ) -> AsyncIterator[tuple[Run, int, int, dict[str, Any] | None]]:
        """Get the next run from the queue, the attempt and drain counts, and encryption context.

        1 is the first attempt, 2 is the first retry, etc. Drains count how
        many times the run was cooperatively drained and re-queued; they are
        handoffs, not failures, and don't count against the retry limit.

        Not exposed via API, no auth.

        Returns:
            AsyncIterator of (run, attempt, drains, encryption_context) tuples
        """
        request = pb.NextRunRequest(wait=wait, limit=limit)

        client = await get_shared_client()
        response = await client.runs.Next(request)

        for run_with_attempt in response.runs:
            run = proto_to_run(run_with_attempt.run)
            encryption_context = extract_encryption_context(run_with_attempt)
            yield (
                run,
                run_with_attempt.attempt,
                run_with_attempt.drains,
                encryption_context,
            )

    @staticmethod
    async def requeue(
        conn,  # Not used in gRPC implementation
        run_id: UUID,
        reason: str,
    ) -> None:
        """Re-queue a drained run: count the drain, then make it pending.

        The core counts the drain before the status write so a claim can't
        race the counter. Apart from the count, this is the retry path's
        pending write, and like it, it is not fenced against a newer claim
        of the run. Not exposed via API, no auth.
        """
        request = pb.RequeueRunRequest(
            run_id=pb.UUID(value=str(run_id)),
            reason=reason,
        )

        client = await get_shared_client()
        await client.runs.Requeue(request)

    class Stream(Authenticated):
        """Stream operations for runs."""

        resource = "threads"

        @staticmethod
        async def subscribe(
            run_id: UUID,
            thread_id: UUID | None = None,
        ) -> GrpcStreamHandler:
            """Subscribe to a run stream via bidirectional gRPC.

            Opens the stream and sends SubscribeRunRequest immediately so the
            server starts buffering events. Returns a handler for join().

            Args:
                run_id: The run ID to stream
                thread_id: The thread ID (required for gRPC)

            Returns:
                GrpcStreamHandler for use with join()
            """
            if thread_id is None:
                raise ValueError("thread_id is required for gRPC streaming")

            handler = GrpcStreamHandler(run_id, thread_id)
            await handler.start()
            return handler

        @staticmethod
        async def join(
            run_id: UUID,
            *,
            stream_channel: Any,  # GrpcStreamHandler, but Any for API compatibility
            thread_id: UUID,
            ignore_404: bool = False,
            cancel_on_disconnect: bool = False,
            stream_mode: list[str] | None = None,
            last_event_id: str | None = None,
            namespaces: list[str] | None = None,
            checkpoint_id: str | None = None,
            ctx: Any = None,
        ):
            """Join the run stream and start receiving events.

            Sends JoinRunRequest with auth filters and config, then yields events.

            Yields tuples of (event_bytes, message_bytes, stream_id_bytes|None).
            """
            handler: GrpcStreamHandler = stream_channel
            stream_modes_pb = _map_stream_modes(stream_mode)
            auth_filters: list[pb.AuthFilter] | None = None

            try:
                auth_filters = await Runs.Stream.handle_event(
                    ctx,
                    "read",
                    Auth.types.ThreadsRead(run_id=run_id, thread_id=thread_id),
                )
                async for event_bytes, message_bytes, stream_id_bytes in handler.join(
                    auth_filters=auth_filters,
                    stream_modes=stream_modes_pb or None,
                    ignore_run_not_found=ignore_404,
                    cancel_on_disconnect=cancel_on_disconnect,
                    last_event_id=last_event_id,
                    namespaces=namespaces,
                    checkpoint_id=checkpoint_id,
                ):
                    yield (event_bytes, message_bytes, stream_id_bytes)
            except AioRpcError as e:
                # Special handling for NOT_FOUND when ignore_404 is set
                if e.code() == StatusCode.NOT_FOUND and ignore_404:
                    return  # Return empty stream
                # Convert all other gRPC errors to HTTP exceptions
                _handle_grpc_error(e)
            except asyncio.CancelledError:
                if cancel_on_disconnect:
                    create_task(
                        _cancel_dropped_join(run_id, thread_id, ctx, auth_filters),
                        ignore_exceptions=(HTTPException,),
                    )
                raise
            finally:
                await handler.close()

        @staticmethod
        async def check_run_stream_auth(
            run_id: UUID,
            thread_id: UUID,
            ctx: Any = None,
        ) -> None:
            """Check auth for streaming a run.

            Verifies the run exists and auth passes before starting the stream.
            This ensures 404/403 errors are raised before the streaming response.
            """
            auth_filters = await Runs.Stream.handle_event(
                ctx,
                "read",
                Auth.types.ThreadsRead(run_id=run_id, thread_id=thread_id),
            )

            client = await get_shared_client()
            request = pb.GetRunRequest(
                run_id=pb.UUID(value=str(run_id)),
                thread_id=pb.UUID(value=str(thread_id)),
                filters=auth_filters,
            )

            try:
                await client.runs.Get(request)
            except AioRpcError as e:
                _handle_grpc_error(e)

        @staticmethod
        async def publish(
            run_id: UUID | str | None,
            event: str,
            message: bytes,
            thread_id: UUID | str,
            *,
            resumable: bool = False,
            publisher_id: str | None = None,
            seq: int | None = None,
        ) -> None:
            """Publish a message to the run stream via gRPC.

            Args:
                run_id: The run ID (* or `None` for thread-level events)
                event: Event type (e.g. 'values', 'updates', 'messages', etc.)
                message: Event payload (serialized JSON or raw bytes)
                thread_id: The thread ID
                resumable: Whether the in-memory runtime keeps the message for a
                    resumed stream. Redis keeps every message for its TTL.
                publisher_id: With `seq`, lets the Redis publish script drop a
                    retried publish instead of adding it twice; the in-memory
                    runtime ignores both. Pass both or neither.
                seq: The event's number within the publisher; retries resend it
            """
            run_id_pb = None if run_id is None or run_id == "*" else pb.UUID(value=str(run_id))
            client = await get_shared_client()
            request = pb.PublishStreamEventRequest(
                run_id=run_id_pb,
                thread_id=pb.UUID(value=str(thread_id)),
                event_type=event,
                message=message,
                resumable=resumable,
                publisher_id=publisher_id,
                seq=seq,
            )
            max_duration_secs = max(0.0, STREAM_PUBLISH_RETRY_MAX_DURATION_SECS)
            initial_interval_secs = max(
                0.001,
                STREAM_PUBLISH_RETRY_INITIAL_INTERVAL_SECS,
            )
            max_interval_secs = max(
                initial_interval_secs,
                STREAM_PUBLISH_RETRY_MAX_INTERVAL_SECS,
            )
            backoff_factor = max(1.0, STREAM_PUBLISH_RETRY_BACKOFF_FACTOR)
            jitter = min(1.0, max(0.0, STREAM_PUBLISH_RETRY_JITTER))

            deadline = time.monotonic() + max_duration_secs
            interval_secs = initial_interval_secs
            attempt = 1

            while True:
                try:
                    await client.runs.Publish(request)
                    return
                except AioRpcError as e:
                    if e.code() not in PUBLISH_RETRIABLE_STATUS_CODES:
                        _raise_stream_publish_exception(e)

                    now = time.monotonic()
                    remaining_secs = deadline - now
                    if remaining_secs <= 0:
                        _raise_stream_publish_exception(e)

                    jitter_multiplier = 1 + random.uniform(-jitter, jitter)
                    retry_delay_secs = max(0.0, interval_secs * jitter_multiplier)
                    retry_delay_secs = min(retry_delay_secs, remaining_secs)

                    await logger.awarning(
                        "Retrying stream publish after retriable gRPC error",
                        run_id=str(run_id) if run_id is not None else "*",
                        thread_id=str(thread_id),
                        event_type=event,
                        attempt=attempt,
                        retry_in_secs=retry_delay_secs,
                        grpc_status=e.code().name,
                    )

                    await asyncio.sleep(retry_delay_secs)
                    interval_secs = min(
                        interval_secs * backoff_factor,
                        max_interval_secs,
                    )
                    attempt += 1

    @staticmethod
    def enter(
        run_id: UUID,
        thread_id: UUID,
        loop: Any,  # unused, for API compatibility
        resumable: bool,
    ):
        """Enter a run context manager for execution.

        Opens a streaming Enter RPC that:
        1. Starts heartbeat and Redis cancellation listening on the server
        2. Streams back control signals (interrupt/rollback) when they occur
        3. Returns a ValueEvent that will be set on interrupt/rollback

        Args:
            run_id: The run ID
            thread_id: The thread ID
            loop: The event loop (unused in gRPC implementation)
            resumable: Whether the run is resumable

        Yields:
            ValueEvent that will be set with UserInterrupt() or UserRollback() if cancelled
        """

        @asynccontextmanager
        async def _enter_impl():
            done = ValueEvent()

            # Open streaming Enter RPC
            client = await get_shared_client()
            enter_request = pb.EnterRunRequest(
                run_id=pb.UUID(value=str(run_id)),
                thread_id=pb.UUID(value=str(thread_id)),
                resumable=resumable,
            )
            enter_stream = client.runs.Enter(enter_request)

            # Background task to listen for control signals from the stream
            async def listen_for_signals():
                try:
                    async for event in enter_stream:
                        if event.action == enum_control_signal.interrupt:
                            logger.info(
                                "Received interrupt signal from gRPC stream",
                                run_id=run_id,
                                thread_id=thread_id,
                            )
                            done.set(
                                UserInterrupt(event.reason) if event.reason else UserInterrupt(),
                            )
                            break
                        elif event.action == enum_control_signal.rollback:
                            logger.info(
                                "Received rollback signal from gRPC stream",
                                run_id=run_id,
                                thread_id=thread_id,
                            )
                            done.set(
                                UserRollback(event.reason) if event.reason else UserRollback(),
                            )
                            break
                except Exception as exc:
                    logger.exception(
                        "listen_for_signals failed",
                        run_id=run_id,
                        thread_id=thread_id,
                        exc_info=exc,
                    )
                    done.set(
                        GrpcRetryableException(
                            f"listen_for_signals failed. \nError: {exc!r}",
                        ),
                    )
                    raise

            listener: asyncio.Task | None = None
            try:
                listener = asyncio.create_task(listen_for_signals())
                yield done
                # Signal done via gRPC (stops heartbeat and cleanup on server)
                await Runs.mark_done(
                    run_id=run_id,
                    thread_id=thread_id,
                    resumable=resumable,
                )
            except GraphDrained as e:
                logger.info(
                    "Run drained, will not signal done",
                    run_id=run_id,
                    thread_id=thread_id,
                    reason=e.reason,
                )
            except GrpcRetryableException:
                logger.info(
                    "Retriable exception, will not signal done",
                    run_id=run_id,
                    thread_id=thread_id,
                )
            except RETRIABLE_EXCEPTIONS:
                logger.info(
                    "Retriable exception, will not signal done",
                    run_id=run_id,
                    thread_id=thread_id,
                )
            except AioRpcError as e:
                if e.code() in GRPC_RETRIABLE_STATUS_CODES:
                    logger.info(
                        "Retriable gRPC error, will not signal done",
                        run_id=run_id,
                        thread_id=thread_id,
                        grpc_code=e.code().name,
                    )
                else:
                    logger.exception(
                        "Non-retriable gRPC error when marking run as done",
                        run_id=run_id,
                        thread_id=thread_id,
                        grpc_code=e.code().name,
                    )
                    raise
            except asyncio.CancelledError:
                logger.info(
                    "Run cancelled, will not signal done",
                    run_id=run_id,
                    thread_id=thread_id,
                )
                raise
            except BaseException:
                logger.exception(
                    "Non-retriable exception when marking run as done",
                    run_id=run_id,
                    thread_id=thread_id,
                )
                raise
            finally:
                # Quiet teardown: cancel listener first, then close stream.
                if listener is not None:
                    listener.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await listener
                if not enter_stream.done():
                    enter_stream.cancel()

        return _enter_impl()

    @staticmethod
    @grpc_error_guard
    async def mark_done(
        run_id: UUID,
        thread_id: UUID,
        resumable: bool,
    ) -> None:
        """Mark a run as done.

        Args:
            run_id: The run ID
            thread_id: The thread ID
            resumable: Whether streaming is resumable
        """
        client = await get_shared_client()
        request = pb.MarkRunDoneRequest(
            run_id=pb.UUID(value=str(run_id)),
            thread_id=pb.UUID(value=str(thread_id)),
            resumable=resumable,
        )
        await client.runs.MarkDone(request)
