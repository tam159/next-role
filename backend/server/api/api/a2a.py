"""Implement A2A (Agent2Agent) endpoint for JSON-RPC 2.0 protocol.

The Agent2Agent (A2A) Protocol is an open standard designed to facilitate
communication and interoperability between independent AI agent systems.

A2A Protocol specification:
https://a2a-protocol.org/dev/specification/

The implementation currently supports JSON-RPC 2.0 transport only.
Push notifications are not implemented.
"""

import asyncio
import base64
import binascii
import functools
import os
import re
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Self, cast

import meteorjson
import structlog
from langgraph_sdk.client import LangGraphClient, get_client
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from typing_extensions import TypedDict

from server.api import __version__
from server.api.api.a2a_wire import normalize_parts, to_v1_response
from server.api.api.a2ui import (
    A2UI_EXTENSION_URI,
    A2UI_MIME_TYPE,
    A2UIValidationError,
    is_a2ui_mime_type,
    normalize_metadata,
    validate_client_metadata,
    validate_payload,
)
from server.api.config import (
    A2A_A2UI_ENABLED,
    A2A_A2UI_TOOL_CALL_RESULTS,
    A2A_ALLOWED_DATA_MIME_TYPES,
    A2A_ALLOWED_TOOL_CALL_RESULTS,
)
from server.api.errors import UserInterrupt, UserRollback
from server.api.metadata import USER_API_URL
from server.api.route import ApiRequest, ApiRoute
from server.api.schema import RunCommand
from server.api.serde import json_dumpb
from server.api.sse import EventSourceResponse
from server.api.utils.cache import LRUCache
from server.api.utils.uuids import uuid7

if TYPE_CHECKING:
    from langgraph_sdk.schema import RunCreateMetadata

logger = structlog.stdlib.get_logger(__name__)

# Cache for assistant schemas (assistant_id -> schemas dict)
_assistant_schemas_cache = LRUCache[dict[str, Any]](max_size=1000, ttl=60)

MAX_HISTORY_LENGTH_REQUESTED = 10
HISTORY_SCOPE_EXTENSION_URI = "https://langchain.com/a2a/extensions/history-scope/v1"
HISTORY_SCOPE_HEADER = "LangGraph-A2A-History-Scope"
A2A_EXTENSIONS_HEADER = "A2A-Extensions"
A2UI_EXTENSIONS_HEADER = "X-A2A-Extensions"
HistoryScope = Literal["context", "task"]


# ============================================================================
# JSON-RPC 2.0 Base Types (shared with MCP)
# ============================================================================


class JsonRpcErrorObject(TypedDict):
    code: int
    message: str
    data: NotRequired[Any]


class JsonRpcRequest(TypedDict):
    jsonrpc: Literal["2.0"]
    id: str | int
    method: str
    params: NotRequired[dict[str, Any]]


class JsonRpcResponse(TypedDict):
    jsonrpc: Literal["2.0"]
    id: str | int
    result: NotRequired[dict[str, Any]]
    error: NotRequired[JsonRpcErrorObject]


# ============================================================================
# A2A Specific Error Codes
# ============================================================================

# Standard JSON-RPC error codes
ERROR_CODE_PARSE_ERROR = -32700
ERROR_CODE_INVALID_REQUEST = -32600
ERROR_CODE_METHOD_NOT_FOUND = -32601
ERROR_CODE_INVALID_PARAMS = -32602
ERROR_CODE_INTERNAL_ERROR = -32603

# A2A-specific error codes (in server error range -32000 to -32099)
ERROR_CODE_TASK_NOT_FOUND = -32001
ERROR_CODE_TASK_NOT_CANCELABLE = -32002
ERROR_CODE_PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
ERROR_CODE_UNSUPPORTED_OPERATION = -32004
ERROR_CODE_CONTENT_TYPE_NOT_SUPPORTED = -32005
ERROR_CODE_INVALID_AGENT_RESPONSE = -32006
ERROR_CODE_VERSION_NOT_SUPPORTED = -32009


# ============================================================================
# Constants and Configuration
# ============================================================================

A2A_PROTOCOL_VERSION = "1.0"
_DEFAULT_A2A_INPUT_MODES = ("application/json", "text/plain")
_DEFAULT_A2A_OUTPUT_MODES = ("application/json", "text/plain")


class InvalidAgentResponseError(ValueError):
    """Raised when public agent output cannot be represented as an A2A part."""


@dataclass(frozen=True)
class A2UIContext:
    enabled: bool
    active: bool
    metadata: dict[str, Any]
    extensions: list[str]
    drop_invalid: bool = False
    mime_type: str = A2UI_MIME_TYPE

    @property
    def negotiated(self) -> bool:
        return self.enabled and self.active

    def part_for(
        self,
        data: object,
        metadata: dict[str, Any],
        *,
        direction: Literal["client", "server"],
    ) -> dict[str, Any] | None:
        if not self.negotiated:
            return None
        try:
            validate_payload(data, direction=direction)
        except A2UIValidationError:
            if not self.drop_invalid:
                raise
            logger.warning("Dropping invalid A2UI payload", direction=direction)
            return None
        return {
            "kind": "data",
            "data": data,
            "metadata": normalize_metadata(metadata, mime_type=self.mime_type),
        }

    def parts_per_message(
        self,
        data: object,
        metadata: dict[str, Any],
        *,
        direction: Literal["client", "server"],
    ) -> list[dict[str, Any]]:
        part = self.part_for(data, metadata, direction=direction)
        if part is None:
            return []
        messages = part["data"] if isinstance(part["data"], list) else [part["data"]]
        return [{**part, "data": message} for message in messages]


_A2UI_DISABLED_CONTEXT = A2UIContext(False, False, {}, [])


@dataclass(frozen=True)
class A2ATask:
    task_id: str
    context_id: str
    run: dict[str, Any]
    state: str
    status_timestamp: str
    task_ids_by_start_id: dict[str, str]


@dataclass(frozen=True)
class RunMessages:
    messages: list[Any]
    added_from: int | None

    @classmethod
    def between(cls, before: list[Any], messages: list[Any]) -> Self:
        if messages[: len(before)] == before:
            return cls(messages, len(before))
        before_ids = {message.get("id") for message in before if isinstance(message, dict)}
        if len(before_ids) != len(before) or None in before_ids:
            return cls(messages, None)
        last_kept = max(
            (
                index
                for index, message in enumerate(messages)
                if isinstance(message, dict) and message.get("id") in before_ids
            ),
            default=-1,
        )
        return cls(messages, last_kept + 1)

    @property
    def added(self) -> list[Any] | None:
        return None if self.added_from is None else self.messages[self.added_from :]

    def stamped(self, task_id: str) -> list[Any]:
        if self.added_from is None or self.added_from >= len(self.messages):
            return self.messages
        message = self.messages[self.added_from]
        if not isinstance(message, dict):
            return self.messages
        additional_kwargs = message.get("additional_kwargs")
        additional_kwargs = dict(additional_kwargs) if isinstance(additional_kwargs, dict) else {}
        stored_a2a = additional_kwargs.get("a2a")
        stored_a2a = dict(stored_a2a) if isinstance(stored_a2a, dict) else {}
        if stored_a2a.get("task_id") or stored_a2a.get("task_start_id"):
            return self.messages
        messages = list(self.messages)
        messages[self.added_from] = {
            **message,
            "additional_kwargs": {
                **additional_kwargs,
                "a2a": {**stored_a2a, "task_id": task_id},
            },
        }
        return messages


# Keep each core search rate-limit charge bounded.
_A2A_CONTEXT_SEARCH_LIMIT = 1000
_A2A_RUN_SCAN_LIMIT = 1000
_A2A_LIST_CONCURRENCY = 10
_TERMINAL_TASK_STATES = frozenset(
    {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_REJECTED",
    },
)


def _a2ui_enabled(assistant: dict[str, Any]) -> bool:
    metadata = assistant.get("metadata")
    a2a_metadata = metadata.get("a2a") if isinstance(metadata, dict) else None
    override = a2a_metadata.get("a2ui") if isinstance(a2a_metadata, dict) else None
    return override if isinstance(override, bool) else A2A_A2UI_ENABLED


def _a2ui_context_for_run(run: dict[str, Any]) -> A2UIContext:
    metadata = run.get("metadata")
    a2a_metadata = metadata.get("a2a") if isinstance(metadata, dict) else None
    if not isinstance(a2a_metadata, dict):
        a2a_metadata = {}
    return A2UIContext(
        enabled=a2a_metadata.get("a2ui") is True,
        active=a2a_metadata.get("a2ui_active") is True,
        metadata={},
        extensions=[],
        mime_type=(
            a2a_metadata["a2ui_mime_type"]
            if is_a2ui_mime_type(a2a_metadata.get("a2ui_mime_type"))
            else A2UI_MIME_TYPE
        ),
    )


def _a2a_run_metadata(
    assistant: dict[str, Any],
    context: A2UIContext,
    *,
    task_id: str | None,
    task_start_id: str | None,
) -> dict[str, Any]:
    metadata = assistant.get("metadata")
    a2a_metadata = metadata.get("a2a") if isinstance(metadata, dict) else None
    inherited = (
        {
            key: value
            for key, value in a2a_metadata.items()
            if key not in {"task_id", "task_start_id"}
        }
        if context.enabled and isinstance(a2a_metadata, dict)
        else {}
    )
    return {
        "a2a": {
            **inherited,
            **({"task_id": task_id} if task_id else {}),
            **({"task_start_id": task_start_id} if task_start_id else {}),
            **({"a2ui": True, "a2ui_active": context.active} if context.enabled else {}),
            **({"a2ui_mime_type": context.mime_type} if context.negotiated else {}),
        },
    }


def _a2ui_message_context(
    params: dict[str, Any],
    assistant: dict[str, Any],
    headers: Headers,
    *,
    default_mime_type: str = A2UI_MIME_TYPE,
) -> A2UIContext:
    message = params.get("message") or {}
    metadata = message.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise A2UIValidationError("Invalid A2A message metadata")
    extensions: list[str] = []
    for header in (A2A_EXTENSIONS_HEADER, A2UI_EXTENSIONS_HEADER):
        for header_value in headers.getlist(header):
            for value in header_value.split(","):
                if (extension := value.strip()) and extension not in extensions:
                    extensions.append(extension)
    mime_type = default_mime_type
    for part in message.get("parts") or []:
        part_metadata = part.get("metadata") if isinstance(part, dict) else None
        if isinstance(part_metadata, dict) and is_a2ui_mime_type(
            part_metadata.get("mimeType"),
        ):
            mime_type = part_metadata["mimeType"]
            break
    return A2UIContext(
        enabled=_a2ui_enabled(assistant),
        active=A2UI_EXTENSION_URI in extensions,
        metadata=metadata,
        extensions=extensions,
        mime_type=mime_type,
    )


# ============================================================================
# Legacy (v0.x) format helpers
# ============================================================================

# Maps for downgrading v1.0 → v0.x values in responses.
_ROLE_V1_TO_LEGACY: dict[str, str] = {
    "ROLE_USER": "user",
    "ROLE_AGENT": "agent",
}
_STATE_V1_TO_LEGACY: dict[str, str] = {
    "TASK_STATE_SUBMITTED": "submitted",
    "TASK_STATE_WORKING": "working",
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_INPUT_REQUIRED": "input-required",
    "TASK_STATE_REJECTED": "rejected",
    "TASK_STATE_AUTH_REQUIRED": "auth-required",
}
# Maps for upgrading v0.x → v1.0 values on input.
_ROLE_LEGACY_TO_V1: dict[str, str] = {v: k for k, v in _ROLE_V1_TO_LEGACY.items()}
_STATE_LEGACY_TO_V1: dict[str, str] = {v: k for k, v in _STATE_V1_TO_LEGACY.items()}


def _normalize_input_role(role: str) -> str:
    """Normalize incoming role to v1.0 format (accept both old and new)."""
    return _ROLE_LEGACY_TO_V1.get(role, role)


def _validate_history_length(history_length: Any) -> str | None:
    """Return an error message when an A2A historyLength is invalid."""

    if history_length is None:
        return None
    if (
        not isinstance(history_length, int)
        or isinstance(history_length, bool)
        or history_length < 0
    ):
        return "historyLength must be a non-negative integer"
    if history_length > MAX_HISTORY_LENGTH_REQUESTED:
        return f"historyLength cannot exceed {MAX_HISTORY_LENGTH_REQUESTED}"
    return None


def _resolve_history_scope(
    options: dict[str, Any],
    headers: Headers,
) -> tuple[HistoryScope, str | None]:
    history_scope = options.get("historyScope")
    if history_scope is None:
        history_scope = headers.get(HISTORY_SCOPE_HEADER, "context")
    if history_scope not in ("context", "task"):
        return "context", "historyScope must be 'context' or 'task'"
    return cast("HistoryScope", history_scope), None


def _to_spec_format(data: Any) -> Any:
    """Recursively convert internal roles/states to A2A spec format.

    Internal code uses uppercase enums (``ROLE_AGENT``, ``TASK_STATE_WORKING``).
    The A2A spec requires lowercase (``agent``, ``working``).  Also unwraps
    the ``{"result": {"task": {…}}}`` wrapper to ``{"result": {…}}``.
    """
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            if k == "role" and isinstance(v, str):
                out[k] = _ROLE_V1_TO_LEGACY.get(v, v)
            elif k == "state" and isinstance(v, str):
                out[k] = _STATE_V1_TO_LEGACY.get(v, v)
            elif k == "result" and isinstance(v, dict) and list(v.keys()) == ["task"]:
                # Unwrap {"result": {"task": {…}}} → {"result": {…}}
                out[k] = _to_spec_format(v["task"])
            else:
                out[k] = _to_spec_format(v)
        return out
    if isinstance(data, list):
        return [_to_spec_format(item) for item in data]
    return data


def _serialize_a2a_sse_payload(data: Any) -> bytes:
    """Serialize one A2A SSE payload without exposing Unicode line boundaries."""

    return (
        json_dumpb(data)
        .replace(b"\xc2\x85", b"\\u0085")
        .replace(b"\xe2\x80\xa8", b"\\u2028")
        .replace(b"\xe2\x80\xa9", b"\\u2029")
    )


@functools.lru_cache(maxsize=1)
def _client() -> LangGraphClient:
    """Get a client for local operations."""
    return get_client(url=None)


def _make_task_id(context_id: str, run_id: str) -> str:
    """Create composite A2A task ID from contextId and run_id.

    A2A spec allows task IDs to be any string (UUIDs are just an example).
    We encode both thread_id (contextId) and run_id to allow tasks/get
    to work without requiring contextId as a separate parameter.

    Format: "{context_id}:{run_id}"
    """
    return f"{context_id}:{run_id}"


def _parse_task_id(task_id: str) -> tuple[str, str]:
    """Parse composite task ID into (context_id, run_id).

    If task_id contains ":", split on first occurrence.
    Otherwise, return empty context_id (caller must get it from params).

    Returns:
        Tuple of (context_id, run_id)
    """
    if ":" in task_id:
        context_id, run_id = task_id.split(":", 1)
        return context_id, run_id
    # Fallback for raw run_id (requires contextId in params)
    return "", task_id


def _http_status_code(exception: Exception) -> int | None:
    response = getattr(exception, "response", None)
    return getattr(response, "status_code", None)


def _run_a2a_metadata(run: dict[str, Any]) -> dict[str, Any]:
    metadata = run.get("metadata")
    a2a = metadata.get("a2a") if isinstance(metadata, dict) else None
    return a2a if isinstance(a2a, dict) else {}


def _task_id_for_run(context_id: str, run: dict[str, Any]) -> str:
    stored_task_id = _run_a2a_metadata(run).get("task_id")
    if isinstance(stored_task_id, str) and stored_task_id:
        return stored_task_id
    return _make_task_id(context_id, str(run["run_id"]))


def _task_ids_by_start_id(
    runs: list[dict[str, Any]],
    context_id: str,
    assistant_id: str,
) -> dict[str, str]:
    task_ids: dict[str, str] = {}
    for run in runs:
        if str(run.get("assistant_id")) != assistant_id:
            continue
        task_start_id = _run_a2a_metadata(run).get("task_start_id")
        if isinstance(task_start_id, str) and task_start_id:
            task_ids[task_start_id] = _task_id_for_run(context_id, run)
    return task_ids


def _run_sort_key(run: dict[str, Any]) -> tuple[str, str]:
    created_at = run.get("created_at")
    if isinstance(created_at, datetime):
        created_at = created_at.isoformat()
    return str(created_at or ""), str(run.get("run_id") or "")


def _latest_run_id(runs: list[dict[str, Any]]) -> str | None:
    return str(max(runs, key=_run_sort_key).get("run_id")) if runs else None


def _runs_for_assistant(
    runs: list[dict[str, Any]],
    assistant_id: str,
) -> list[dict[str, Any]]:
    return sorted(
        (run for run in runs if str(run.get("assistant_id")) == assistant_id),
        key=_run_sort_key,
        reverse=True,
    )


async def _list_context_runs(
    client: LangGraphClient,
    *,
    context_id: str,
    headers: Headers | dict[str, Any] | None,
) -> list[dict[str, Any]]:
    runs = await client.runs.list(
        context_id,
        limit=_A2A_RUN_SCAN_LIMIT,
        headers=headers,
    )
    if len(runs) == _A2A_RUN_SCAN_LIMIT:
        await logger.awarning(
            "A2A context run scan reached its limit; task state or history may be truncated",
            context_id=context_id,
            run_scan_limit=_A2A_RUN_SCAN_LIMIT,
        )
    return runs


def _lg_status_to_a2a_state(lg_status: str) -> str:
    """Map a LangGraph run status to an A2A task state."""
    mapping = {
        "pending": "TASK_STATE_SUBMITTED",
        "running": "TASK_STATE_WORKING",
        "success": "TASK_STATE_COMPLETED",
        # LangGraph uses this for an externally canceled run. Graph-level HITL
        # interrupts finish the run successfully and interrupt the thread.
        "interrupted": "TASK_STATE_CANCELED",
        "error": "TASK_STATE_FAILED",
        "timeout": "TASK_STATE_FAILED",
    }
    return mapping.get(lg_status, "TASK_STATE_SUBMITTED")


_CANCEL_ERROR_NAMES = frozenset({UserInterrupt.__name__, UserRollback.__name__})


def _is_cancel_error(error: object) -> bool:
    return isinstance(error, dict) and error.get("error") in _CANCEL_ERROR_NAMES


def _task_state_for_run(
    run: dict[str, Any],
    thread: dict[str, Any] | None = None,
) -> str:
    state = _lg_status_to_a2a_state(run.get("status", "unknown"))
    if (
        run.get("status") == "success"
        and thread is not None
        and thread.get("status") == "interrupted"
    ):
        return "TASK_STATE_INPUT_REQUIRED"
    return state


def _run_timestamp(run: dict[str, Any]) -> str:
    timestamp = run.get("updated_at") or run.get("created_at")
    if isinstance(timestamp, datetime):
        return timestamp.isoformat()
    if isinstance(timestamp, str):
        return timestamp
    return datetime.now(UTC).isoformat()


async def _resolve_task(
    client: LangGraphClient,
    *,
    task_id: str,
    context_id: str | None,
    assistant_id: str,
    headers: Headers | dict[str, Any] | None,
) -> A2ATask | None:
    parsed_context_id, anchor_run_id = _parse_task_id(task_id)
    if parsed_context_id and context_id and parsed_context_id != context_id:
        return None
    resolved_context_id = context_id or parsed_context_id
    if not resolved_context_id:
        return None

    try:
        anchor_run, thread = await asyncio.gather(
            client.runs.get(
                thread_id=resolved_context_id,
                run_id=anchor_run_id,
                headers=headers,
            ),
            client.threads.get(resolved_context_id, headers=headers),
        )
    except Exception as exc:
        if _http_status_code(exc) in {400, 404, 422}:
            return None
        raise
    if str(anchor_run.get("assistant_id")) != assistant_id:
        return None

    anchor_stored_task_id = _run_a2a_metadata(anchor_run).get("task_id")
    if (
        isinstance(anchor_stored_task_id, str)
        and anchor_stored_task_id
        and anchor_stored_task_id != task_id
    ):
        return None

    runs = await _list_context_runs(
        client,
        context_id=resolved_context_id,
        headers=headers,
    )
    latest_run = anchor_run
    context_latest_run_id = _latest_run_id(runs)
    is_context_latest = False
    for run in _runs_for_assistant(runs, assistant_id):
        if str(run.get("run_id")) == anchor_run_id or (
            _run_a2a_metadata(run).get("task_id") == task_id
        ):
            latest_run = run
            is_context_latest = str(run.get("run_id")) == context_latest_run_id
            break

    return A2ATask(
        task_id=task_id,
        context_id=resolved_context_id,
        run=latest_run,
        state=_task_state_for_run(latest_run, thread if is_context_latest else None),
        status_timestamp=_run_timestamp(latest_run),
        task_ids_by_start_id=_task_ids_by_start_id(
            runs,
            resolved_context_id,
            assistant_id,
        ),
    )


async def _get_assistant(
    assistant_id: str,
    headers: Headers | dict[str, Any] | None,
) -> dict[str, Any]:
    """Get assistant with proper 404 error handling.

    Args:
        assistant_id: The assistant ID to get
        headers: Request headers

    Returns:
        The assistant dictionary

    Raises:
        ValueError: If assistant not found or other errors
    """
    try:
        return await get_client().assistants.get(assistant_id, headers=headers)
    except Exception as e:
        if (
            hasattr(e, "response")
            and hasattr(e.response, "status_code")
            and e.response.status_code == 404
        ):
            raise ValueError(f"Assistant '{assistant_id}' not found") from e
        raise ValueError(f"Failed to get assistant '{assistant_id}': {e}") from e


async def _validate_supports_messages(
    assistant: dict[str, Any],
    headers: Headers | dict[str, Any] | None,
    parts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate that assistant supports messages if text or file parts are present.

    If the parts contain text or file parts, the agent must support the 'messages' field.
    If the parts only contain data parts, no validation is performed.

    Args:
        assistant: The assistant dictionary
        headers: Request headers
        parts: The original A2A message parts

    Returns:
        The schemas dictionary from the assistant

    Raises:
        ValueError: If assistant doesn't support messages when text or file parts are present
    """
    assistant_id = assistant["assistant_id"]

    cached_schemas = await _assistant_schemas_cache.get(assistant_id)
    if cached_schemas is not None:
        schemas = cached_schemas
    else:
        try:
            schemas = await get_client().assistants.get_schemas(
                assistant_id,
                headers=headers,
            )
            _assistant_schemas_cache.set(assistant_id, schemas)
        except Exception as e:
            raise ValueError(
                f"Failed to get schemas for assistant '{assistant_id}': {e}",
            ) from e

    # Validate messages field only if there are text or file parts
    has_message_parts = any(
        ("text" in part)
        or ("file" in part)
        or (
            "data" in part
            and isinstance(part.get("metadata"), dict)
            and is_a2ui_mime_type(part["metadata"].get("mimeType"))
        )
        for part in parts
        if isinstance(part, dict)
    )
    if has_message_parts:
        input_schema = schemas.get("input_schema") or schemas.get("state_schema")
        if not input_schema:
            raise ValueError(
                f"Assistant '{assistant_id}' has no input schema defined. "
                f"A2A conversational agents using text or file parts must have an input schema with a 'messages' field.",
            )

        properties = input_schema.get("properties", {})
        if "messages" not in properties:
            graph_id = assistant["graph_id"]
            raise ValueError(
                f"Assistant '{assistant_id}' (graph '{graph_id}') does not support A2A conversational messages. "
                f"Graph input schema must include a 'messages' field to accept text or file parts. "
                f"Available input fields: {list(properties.keys())}",
            )

    return schemas


def _extract_and_validate_command(
    message: dict[str, Any],
    context_id: str | None,
) -> tuple[RunCommand | None, dict[str, Any] | None]:
    """Extract and validate command field from A2A message.

    Args:
        message: The A2A message dict
        context_id: The context ID (thread ID) from the message

    Returns:
        Tuple of (command, error_dict). If validation passes, error_dict is None.
        If validation fails, command is None and error_dict contains code/message.
    """
    command: RunCommand | None = message.get("command")

    if command is not None and command.get("resume") and not context_id:
        # Validate that resume requires contextId (maps to thread_id)
        return None, {
            "code": ERROR_CODE_INVALID_PARAMS,
            "message": "contextId is required when resuming a task with command.resume",
        }

    return command, None


def _extract_resume_from_parts(
    parts: list[dict[str, Any]],
) -> tuple[Any | None, dict[str, Any] | None]:
    """Extract resume payload from A2A data parts.

    Returns:
        Tuple of (resume_value, error_dict). If no resume payload is found,
        resume_value is None and error_dict is None.
    """
    resume_values = []
    for part in parts:
        if "data" not in part:
            continue
        part_data = part.get("data")
        if not isinstance(part_data, dict):
            continue
        if "resume" in part_data:
            resume_values.append(part_data.get("resume"))

    if not resume_values:
        return None, None
    if len(resume_values) > 1:
        return None, {
            "code": ERROR_CODE_INVALID_PARAMS,
            "message": "Only one resume value is allowed in data parts",
        }

    return resume_values[0], None


def _extract_text_from_parts(parts: list[dict[str, Any]]) -> str | None:
    texts: list[str] = []
    for part in parts:
        if "text" not in part:
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    if not texts:
        return None
    return "\n".join(texts)


async def _is_thread_interrupted(
    client: LangGraphClient,
    context_id: str,
    headers: Headers,
    *,
    attempts: int = 3,
    delay_seconds: float = 0.05,
) -> bool:
    for attempt in range(attempts):
        try:
            thread_info = await client.threads.get(
                thread_id=context_id,
                headers=headers,
            )
        except Exception:
            return False
        if thread_info.get("status") == "interrupted":
            return True
        if attempt < attempts - 1:
            await asyncio.sleep(delay_seconds)
    return False


async def _maybe_promote_resume_to_command(
    *,
    client: LangGraphClient,
    parts: list[dict[str, Any]],
    context_id: str | None,
    task_id: str | None,
    input_content: dict[str, Any],
    headers: Headers,
) -> tuple[RunCommand | None, dict[str, Any] | None, dict[str, Any]]:
    """Convert resume content to a command when the thread is interrupted."""
    resume_value, resume_error = _extract_resume_from_parts(parts)
    resume_source = "data" if resume_value is not None else None
    if resume_error:
        return None, resume_error, input_content

    if resume_source is None:
        text_resume = _extract_text_from_parts(parts)
        if text_resume is not None:
            resume_value = text_resume
            resume_source = "text"

    if resume_source is None:
        return None, None, input_content
    if resume_source == "data":
        if not context_id or not task_id:
            return (
                None,
                {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "contextId and taskId are required when resuming a task",
                },
                input_content,
            )
        if not await _is_thread_interrupted(client, context_id, headers):
            return (
                None,
                {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Task is not awaiting input",
                },
                input_content,
            )
        if "resume" in input_content:
            input_content = dict(input_content)
            input_content.pop("resume", None)
        return {"resume": resume_value}, None, input_content

    if not context_id:
        return None, None, input_content
    if not task_id:
        return None, None, input_content
    if not await _is_thread_interrupted(client, context_id, headers):
        return None, None, input_content

    if resume_source == "text" and "messages" in input_content:
        input_content = dict(input_content)
        input_content.pop("messages", None)

    return {"resume": resume_value}, None, input_content


def _mime_to_block_type(mime_type: str | None) -> str:
    """Map a MIME type to a LangChain multimodal content-block type."""
    if isinstance(mime_type, str):
        top = mime_type.split("/", 1)[0].strip().lower()
        if top in ("image", "audio", "video"):
            return top
    return "file"


def _a2a_file_part_to_content_block(part: dict[str, Any]) -> dict[str, Any]:
    """Convert an A2A FilePart to a LangChain multimodal content block.

    URI values are passed through as ``url`` and are never fetched server-side
    (SSRF safety).
    """
    file_obj = part.get("file")
    if not isinstance(file_obj, dict):
        raise ValueError("FilePart must contain a 'file' object with 'bytes' or 'uri'.")
    data_b64, uri = file_obj.get("bytes"), file_obj.get("uri")
    if data_b64 is None and uri is None:
        raise ValueError("FilePart 'file' must contain either 'bytes' or 'uri'.")
    if data_b64 is not None and uri is not None:
        raise ValueError("FilePart 'file' must contain only one of 'bytes' or 'uri'.")
    mime_type = file_obj.get("mimeType")
    block: dict[str, Any] = {"type": _mime_to_block_type(mime_type)}
    if data_b64 is not None:
        block["base64"] = data_b64
    else:
        block["url"] = uri
    if mime_type:
        block["mime_type"] = mime_type
    if file_obj.get("name"):
        block["extras"] = {"filename": file_obj["name"]}
    return block


def _process_a2a_message_parts(
    parts: list[dict[str, Any]],
    message_role: str,
    message_id: str,
    *,
    a2ui: A2UIContext,
    task_id: str | None = None,
    task_start_id: str | None = None,
) -> dict[str, Any]:
    """Convert A2A message parts to LangChain messages format.

    Text-only messages keep today's per-part string content. When a file or
    A2UI part is present, emit one consolidated message whose ``content`` is an
    ordered list of LangChain content blocks.

    Args:
        parts: List of A2A message parts
        message_role: A2A message role ("ROLE_USER" or "ROLE_AGENT")

    Returns:
        Input content with messages in LangChain format

    Raises:
        ValueError: If message parts are invalid
    """
    messages = []
    additional_data = {}
    content_blocks: list[dict[str, Any]] = []
    validate_client_metadata(a2ui.metadata)
    has_content_blocks = any(
        isinstance(part, dict)
        and (
            "file" in part
            or (
                "data" in part
                and isinstance(part.get("metadata"), dict)
                and is_a2ui_mime_type(part["metadata"].get("mimeType"))
            )
        )
        for part in parts
    )
    langgraph_role = "human" if message_role == "ROLE_USER" else "assistant"

    for part in parts:
        if not isinstance(part, dict):
            raise ValueError(
                "Each message part must be an object. "
                "A2A agents support 'text', 'data', and 'file' parts only.",
            )

        present_keys = [k for k in ("text", "file", "data") if k in part]
        if len(present_keys) > 1:
            raise ValueError(
                "Each message part must contain exactly one of 'text', 'file', or 'data'. "
                f"Got multiple: {present_keys}.",
            )

        if "text" in part:
            if has_content_blocks:
                content_blocks.append({"type": "text", "text": part["text"]})
            else:
                messages.append(
                    {
                        "role": langgraph_role,
                        "content": part["text"],
                        "id": message_id,
                    },
                )

        elif "file" in part:
            content_blocks.append(_a2a_file_part_to_content_block(part))

        elif "data" in part:
            part_data = part.get("data", {})
            part_metadata = part.get("metadata") if isinstance(part.get("metadata"), dict) else {}
            if is_a2ui_mime_type(part_metadata.get("mimeType")):
                if not a2ui.enabled:
                    raise A2UIValidationError("A2UI is not enabled for this agent")
                if not a2ui.active:
                    raise A2UIValidationError("The A2UI extension must be activated")
                validate_payload(part_data, direction="client")
                content_blocks.append(
                    {
                        "type": "data",
                        "data": part_data,
                        "metadata": normalize_metadata(
                            part_metadata,
                            mime_type=a2ui.mime_type,
                        ),
                    },
                )
                continue

            # Non-A2UI data parts remain structured top-level input parameters.
            if not isinstance(part_data, dict):
                raise ValueError(
                    "DataPart must contain a JSON object in the 'data' field",
                )
            additional_data.update(part_data)

        else:
            raise ValueError(
                "Unsupported part type. A2A agents support 'text', 'data', and 'file' parts only.",
            )

    if has_content_blocks:
        messages.append(
            {
                "role": langgraph_role,
                "content": content_blocks,
                "id": message_id,
            },
        )

    if task_id or task_start_id or a2ui.metadata or a2ui.extensions:
        a2a_data = {
            **({"task_id": task_id} if task_id else {}),
            **({"task_start_id": task_start_id} if task_start_id else {}),
            **({"metadata": a2ui.metadata} if a2ui.metadata else {}),
            **({"extensions": a2ui.extensions} if a2ui.extensions else {}),
        }
        for graph_message in messages:
            graph_message["additional_kwargs"] = {"a2a": a2a_data}

    if not messages and not additional_data:
        raise ValueError(
            "Message must contain at least one valid text, data, or file part",
        )

    # Create input with messages in LangChain format
    input_content = {}
    if messages:
        input_content["messages"] = messages
    if additional_data:
        input_content.update(additional_data)

    return input_content


_USER_MESSAGE_TYPES = {"human", "humanmessage", "humanmessagechunk"}
_AGENT_MESSAGE_TYPES = {"ai", "aimessage", "aimessagechunk"}
_ROLE_DEFINED_MESSAGE_TYPES = {"chat", "chatmessage", "chatmessagechunk"}
_USER_MESSAGE_ROLES = {"human", "user"}
_AGENT_MESSAGE_ROLES = {"agent", "assistant"}
_MEDIA_CONTENT_BLOCK_TYPES = {"audio", "file", "image", "video"}


def _normalize_message_label(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.lower().replace("_", "").replace("-", "")


def _a2a_role_for_message(
    message: dict[str, Any],
) -> Literal["ROLE_AGENT", "ROLE_USER"] | None:
    """Map public LangChain messages to A2A roles and reject internals."""

    message_type = _normalize_message_label(message.get("type"))
    message_role = _normalize_message_label(message.get("role"))
    type_role: Literal["ROLE_AGENT", "ROLE_USER"] | None = None
    role_role: Literal["ROLE_AGENT", "ROLE_USER"] | None = None
    if message_type:
        if message_type in _USER_MESSAGE_TYPES:
            type_role = "ROLE_USER"
        elif message_type in _AGENT_MESSAGE_TYPES:
            type_role = "ROLE_AGENT"
        elif message_type in _ROLE_DEFINED_MESSAGE_TYPES:
            pass
        else:
            return None
    if message_role:
        if message_role in _USER_MESSAGE_ROLES:
            role_role = "ROLE_USER"
        elif message_role in _AGENT_MESSAGE_ROLES:
            role_role = "ROLE_AGENT"
        else:
            return None
    if type_role is not None and role_role is not None and type_role != role_role:
        return None
    return type_role or role_role


def _content_block_to_a2a_file_part(block: dict[str, Any]) -> dict[str, Any]:
    """Convert one canonical LangChain media block to an A2A FilePart."""

    source = next(
        (key for key in ("base64", "data", "url") if block.get(key) is not None),
        None,
    )
    if source is None:
        raise InvalidAgentResponseError(
            "Media content blocks must contain 'base64', 'data', or 'url'.",
        )

    value = block[source]
    file_obj: dict[str, Any] = {}
    if source == "url":
        if not isinstance(value, str) or not value:
            raise InvalidAgentResponseError(
                "Media content block 'url' must be a non-empty string.",
            )
        file_obj["uri"] = value
    else:
        if source == "data" and isinstance(value, (bytes, bytearray)):
            value = base64.b64encode(value).decode("ascii")
        if not isinstance(value, str):
            raise InvalidAgentResponseError(
                f"Media content block '{source}' must be base64-encoded text or bytes.",
            )
        compact_value = "".join(value.split())
        padded_value = compact_value + ("=" * (-len(compact_value) % 4))
        try:
            decoded = base64.b64decode(
                padded_value,
                altchars=b"-_",
                validate=True,
            )
        except (binascii.Error, ValueError) as e:
            raise InvalidAgentResponseError(
                f"Media content block '{source}' must contain valid base64 data.",
            ) from e
        file_obj["bytes"] = base64.b64encode(decoded).decode("ascii")

    mime_type = block.get("mime_type")
    if mime_type is not None:
        if not isinstance(mime_type, str):
            raise InvalidAgentResponseError(
                "Media content block 'mime_type' must be a string.",
            )
        if mime_type:
            file_obj["mimeType"] = mime_type

    filename = block.get("filename")
    if filename is None:
        extras = block.get("extras")
        if isinstance(extras, dict):
            filename = extras.get("filename")
    if filename is not None:
        if not isinstance(filename, str):
            raise InvalidAgentResponseError(
                "Media content block filename must be a string.",
            )
        if filename:
            file_obj["name"] = filename

    return {"kind": "file", "file": file_obj}


def _data_block_to_a2a_part(
    block: dict[str, Any],
    *,
    a2ui: A2UIContext,
    a2ui_direction: Literal["client", "server"],
) -> dict[str, Any] | None:
    metadata = block.get("metadata") if isinstance(block.get("metadata"), dict) else {}
    mime_type = metadata.get("mimeType")
    if is_a2ui_mime_type(mime_type):
        return a2ui.part_for(block.get("data"), metadata, direction=a2ui_direction)
    if mime_type not in A2A_ALLOWED_DATA_MIME_TYPES:
        return None
    data = block.get("data")
    if not isinstance(data, dict):
        if a2ui.drop_invalid:
            logger.warning("Dropping non-object data block", mime_type=mime_type)
            return None
        raise InvalidAgentResponseError(
            f"Data content block with mimeType '{mime_type}' must contain a JSON object.",
        )
    return {"kind": "data", "data": data, "metadata": metadata}


def _content_to_a2a_parts(
    content: Any,
    *,
    a2ui: A2UIContext,
    a2ui_direction: Literal["client", "server"] = "server",
) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"kind": "text", "text": content}]
    if content is None:
        return []
    if not isinstance(content, list):
        return [{"kind": "text", "text": str(content)}]

    parts: list[dict[str, Any]] = []
    text_parts: list[str] = []

    def flush_text() -> None:
        if text_parts:
            parts.append({"kind": "text", "text": "".join(text_parts)})
            text_parts.clear()

    for block in content:
        if isinstance(block, str):
            text_parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                text_parts.append(text)
        elif isinstance(block, dict) and block.get("type") == "data":
            part = _data_block_to_a2a_part(
                block,
                a2ui=a2ui,
                a2ui_direction=a2ui_direction,
            )
            if part is not None:
                flush_text()
                parts.append(part)
        elif isinstance(block, dict) and block.get("type") in _MEDIA_CONTENT_BLOCK_TYPES:
            flush_text()
            parts.append(_content_block_to_a2a_file_part(block))

    flush_text()
    return parts


def _a2a_parts_have_content(parts: list[dict[str, Any]]) -> bool:
    """Return whether converted parts contain public text or file content."""

    return any(
        part.get("kind") in {"data", "file"}
        or (part.get("kind") == "text" and bool(part.get("text")))
        for part in parts
    )


def _content_to_text(content: Any) -> str:
    """Convert public LangChain message content to A2A text."""

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                text_parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
        return "".join(text_parts)
    if content is None:
        return ""
    return str(content)


def _current_turn(messages: list[object]) -> list[object]:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and _a2a_role_for_message(message) == "ROLE_USER":
            return messages[index + 1 :]
    return messages


def _extract_a2a_response(
    result: dict[str, Any],
    *,
    a2ui: A2UIContext,
    turn: list[object] | None = None,
) -> list[dict[str, Any]]:
    if "__error__" in result:
        return [{"kind": "text", "text": str(result)}]

    if "messages" not in result:
        return [{"kind": "text", "text": str(result)}]

    messages = result["messages"]
    if not isinstance(messages, list) or not messages:
        return [{"kind": "text", "text": str(result)}]

    turn = _current_turn(messages) if turn is None else turn
    tool_ui = [part for message in turn for part in _tool_result_a2ui_parts(message, a2ui)]
    for message in reversed(turn):
        if (
            isinstance(message, dict)
            and _a2a_role_for_message(message) == "ROLE_AGENT"
            and "content" in message
        ):
            reply = _content_to_a2a_parts(message["content"], a2ui=a2ui)
            if _a2a_parts_have_content(reply):
                return [*reply, *tool_ui]

    return tool_ui or [{"kind": "text", "text": ""}]


def _create_interrupt_artifact(interrupts: list[dict[str, Any]]) -> dict[str, Any]:
    """Create an A2A artifact from interrupt data.

    Args:
        interrupts: List of interrupt objects with 'id' and 'value' keys and an
            optional 'response_schema'

    Returns:
        A2A artifact dict with interrupt data parts
    """
    interrupt_parts = []
    for interrupt_obj in interrupts:
        data = {"id": interrupt_obj.get("id"), "value": interrupt_obj.get("value")}
        if (schema := interrupt_obj.get("response_schema")) is not None:
            data["response_schema"] = schema
        interrupt_parts.append({"kind": "data", "data": data})
    return {
        "artifactId": str(uuid.uuid4()),
        "name": "Interrupt",
        "description": "Agent requires input to continue",
        "parts": interrupt_parts,
    }


def _create_response_artifact(
    parts: list[dict[str, Any]],
    assistant_id: str,
) -> dict[str, Any]:
    """Create an A2A artifact carrying the agent's final response parts.

    Shared by ``message/send`` and ``message/stream`` so both paths return the
    same first-class Artifact shape. Per A2A spec section 3.7, task outputs
    SHOULD be returned via Artifacts rather than embedded in a status Message.

    Args:
        parts: The final response parts (from ``_extract_a2a_response``).
        assistant_id: The assistant ID, used only for the description.

    Returns:
        A2A artifact dict containing the ordered public response parts.
    """
    return {
        "artifactId": str(uuid.uuid4()),
        "name": "Assistant Response",
        "description": f"Response from assistant {assistant_id}",
        "parts": parts,
    }


def _create_response_artifact_update(
    *,
    task_id: str,
    context_id: str,
    parts: list[dict[str, Any]],
    assistant_id: str,
) -> dict[str, Any]:
    """Create a final streaming update containing the response artifact."""

    return {
        "taskId": task_id,
        "contextId": context_id,
        "kind": "artifact-update",
        "artifact": _create_response_artifact(parts, assistant_id),
        "append": False,
        "lastChunk": True,
    }


def _tool_call_id(message: dict[str, Any]) -> str | None:
    tool_call_id = message.get("tool_call_id")
    return tool_call_id if isinstance(tool_call_id, str) and tool_call_id else None


def _tool_result_data(message: dict[str, Any]) -> dict[str, Any] | None:
    tool_call_id = _tool_call_id(message)
    if tool_call_id is None:
        return None

    if (
        A2A_ALLOWED_TOOL_CALL_RESULTS is not None
        and message.get("name") not in A2A_ALLOWED_TOOL_CALL_RESULTS
    ):
        return None

    result: dict[str, Any] = {"toolCallId": tool_call_id}
    content = message.get("content")
    if content not in (None, ""):
        result["content"] = content
    for key in ("name", "status"):
        value = message.get(key)
        if isinstance(value, str) and value:
            result[key] = value
    return result


def _tool_results_data_part(
    tool_results: list[dict[str, Any]],
    *,
    v1: bool = False,
) -> dict[str, Any]:
    """Wrap one or more tool results in a single A2A DataPart."""

    return {
        "kind": "data",
        "data": {"toolResults" if v1 else "tool_results": tool_results},
    }


def _tool_result_a2ui_parts(message: object, a2ui: A2UIContext) -> list[dict[str, Any]]:
    if (
        not a2ui.negotiated
        or not isinstance(message, dict)
        or message.get("name") not in A2A_A2UI_TOOL_CALL_RESULTS
        or message.get("status") == "error"
        or _tool_call_id(message) is None
    ):
        return []
    content = message.get("content")
    try:
        data = meteorjson.loads(content) if isinstance(content, str) else content
    except meteorjson.JSONDecodeError:
        logger.warning("Dropping non-JSON A2UI tool result", tool=message.get("name"))
        return []
    return replace(a2ui, drop_invalid=True).parts_per_message(
        data,
        {"mimeType": a2ui.mime_type},
        direction="server",
    )


def _lc_stream_items_to_a2a_message(
    items: list[dict[str, Any]],
    *,
    task_id: str,
    context_id: str,
    role: Literal["ROLE_AGENT", "ROLE_USER"] = "ROLE_AGENT",
    v1: bool = False,
) -> dict[str, Any]:
    """Convert LangChain stream "messages/*" items into a valid A2A Message.

    This takes the list found in a messages/* StreamPart's data field and
    constructs a single A2A Message object. Only public agent prose becomes
    text; internal system/tool prose and LangChain metadata are omitted.
    Correlated tool results are published separately as a structured DataPart
    so data-consuming clients keep receiving them without tool output ever
    being rendered as agent speech.

    Args:
        items: List of LangChain message dicts from stream (e.g., with keys like
            "content", "type", "response_metadata", "tool_calls", etc.)
        task_id: The A2A task ID this message belongs to
        context_id: The A2A context ID (thread) for grouping
        role: A2A role; defaults to "agent" for streamed assistant output

    Returns:
        A2A Message dict with required fields and minimally valid parts.
    """
    # Aggregate any text content across items
    text_parts: list[str] = []
    tool_results: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if _a2a_role_for_message(it) is None:
            tool_result = _tool_result_data(it)
            if tool_result is not None:
                tool_results.append(tool_result)
            continue
        text = _content_to_text(it.get("content"))
        if text:
            text_parts.append(text)

    parts: list[dict[str, Any]] = []
    if text_parts:
        parts.append({"kind": "text", "text": "".join(text_parts)})
    if tool_results:
        parts.append(_tool_results_data_part(tool_results, v1=v1))

    # Ensure we always produce a minimally valid A2A Message
    if not parts:
        parts = [{"kind": "text", "text": ""}]

    return {
        "kind": "message",
        "role": role,
        "parts": parts,
        "messageId": str(uuid.uuid4()),
        "taskId": task_id,
        "contextId": context_id,
    }


def _lc_items_to_status_update_event(
    items: list[dict[str, Any]],
    *,
    task_id: str,
    context_id: str,
    state: str = "TASK_STATE_WORKING",
    v1: bool = False,
) -> dict[str, Any]:
    """Build a TaskStatusUpdateEvent embedding a converted A2A Message.

    This avoids emitting standalone Message results (which some clients reject)
    and keeps message content within the status update per spec.
    """
    message = _lc_stream_items_to_a2a_message(
        items,
        task_id=task_id,
        context_id=context_id,
        role="ROLE_AGENT",
        v1=v1,
    )
    return {
        "taskId": task_id,
        "contextId": context_id,
        "kind": "status-update",
        "status": {
            "state": state,
            "message": message,
            "timestamp": datetime.now(UTC).isoformat(),
        },
        "final": False,
    }


def _map_runs_create_error_to_rpc(
    exception: Exception,
    assistant_id: str,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Map runs.create() exceptions to A2A JSON-RPC error responses.

    Args:
        exception: Exception from runs.create()
        assistant_id: The assistant ID that was used
        thread_id: The thread ID that was used (if any)

    Returns:
        A2A error response dictionary
    """
    if hasattr(exception, "response") and hasattr(exception.response, "status_code"):
        status_code = exception.response.status_code
        error_text = str(exception)

        if status_code == 404:
            # Check if it's a thread or assistant not found
            if "thread" in error_text.lower() or "Thread" in error_text:
                return {
                    "error": {
                        "code": ERROR_CODE_INVALID_PARAMS,
                        "message": f"Thread '{thread_id}' not found. Please create the thread first before sending messages to it.",
                        "data": {
                            "thread_id": thread_id,
                            "error_type": "thread_not_found",
                        },
                    },
                }
            else:
                return {
                    "error": {
                        "code": ERROR_CODE_INVALID_PARAMS,
                        "message": f"Assistant '{assistant_id}' not found",
                    },
                }
        elif status_code == 400:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": f"Invalid request: {error_text}",
                },
            }
        elif status_code == 403:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Access denied to assistant or thread",
                },
            }
        else:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": f"Failed to create run: {error_text}",
                },
            }

    return {
        "error": {
            "code": ERROR_CODE_INTERNAL_ERROR,
            "message": "Internal server error",
        },
    }


def _convert_messages_to_a2a_format(
    messages: list[dict[str, Any]],
    task_id: str,
    context_id: str,
    *,
    history_length: int | None = None,
    history_scope: HistoryScope = "context",
    a2ui: A2UIContext,
    task_ids_by_start_id: dict[str, str] | None = None,
    v1: bool = False,
) -> list[dict[str, Any]]:
    """Convert LangChain messages to A2A message format.

    Public human/agent turns become text (and file) parts. Internal messages
    never become prose: a system prompt or uncorrelated tool output is dropped
    outright, while a tool result correlated by ``tool_call_id`` is published
    as a data-only agent message so clients can consume the structured payload
    without it being rendered as agent speech.

    Args:
        messages: List of LangChain messages
        task_id: Requested task ID and context-scope fallback for legacy messages
        context_id: The context ID to assign to all messages
        history_length: Maximum number of visible A2A messages to return.
        history_scope: Whether to return the whole context or only this task.

    Returns:
        List of A2A messages
    """

    history_a2ui = replace(a2ui, drop_invalid=True)

    # A task-stamped user message starts a new provenance segment. Agent and
    # tool messages that follow belong to that task until the next stamped turn.
    current_task_id: str | None = None if history_scope == "task" else task_id
    known_task_ids = (
        set(task_ids_by_start_id.values()) if task_ids_by_start_id is not None else None
    )

    # Convert each LangChain message to A2A format
    a2a_messages = []
    for msg in messages:
        if isinstance(msg, dict):
            additional_kwargs = msg.get("additional_kwargs")
            stored_a2a = (
                additional_kwargs.get("a2a") if isinstance(additional_kwargs, dict) else None
            )
            stored_task_id = stored_a2a.get("task_id") if isinstance(stored_a2a, dict) else None
            stored_task_start_id = (
                stored_a2a.get("task_start_id") if isinstance(stored_a2a, dict) else None
            )
            if isinstance(stored_task_id, str) and stored_task_id:
                current_task_id = (
                    stored_task_id
                    if known_task_ids is None
                    or stored_task_id == task_id
                    or stored_task_id in known_task_ids
                    else None
                )
            elif isinstance(stored_task_start_id, str) and stored_task_start_id:
                if task_ids_by_start_id is not None:
                    current_task_id = task_ids_by_start_id.get(stored_task_start_id)
                elif history_scope == "task":
                    current_task_id = None

            if current_task_id is None:
                continue

            a2a_role = _a2a_role_for_message(msg)

            if a2a_role is None:
                parts = []
                if (tool_result := _tool_result_data(msg)) is not None:
                    parts.append(_tool_results_data_part([tool_result], v1=v1))
                parts.extend(_tool_result_a2ui_parts(msg, history_a2ui))
                if not parts:
                    continue
                a2a_role = "ROLE_AGENT"
            else:
                parts = _content_to_a2a_parts(
                    msg.get("content", ""),
                    a2ui=history_a2ui,
                    a2ui_direction=("client" if a2a_role == "ROLE_USER" else "server"),
                )
                if a2a_role == "ROLE_AGENT" and not _a2a_parts_have_content(parts):
                    continue
                if not parts:
                    parts = [{"kind": "text", "text": ""}]

            a2a_message = {
                "kind": "message",
                "role": a2a_role,
                "parts": parts,
                "messageId": msg.get("id") or str(uuid7()),
                "taskId": current_task_id,
                "contextId": context_id,
            }
            a2a_messages.append(a2a_message)

    if history_scope == "task":
        a2a_messages = [message for message in a2a_messages if message["taskId"] == task_id]
    if history_length is None:
        return a2a_messages
    if history_length == 0:
        return []
    return a2a_messages[-history_length:]


async def _create_task_response(
    task_id: str,
    context_id: str,
    result: dict[str, Any],
    assistant_id: str,
    a2ui: A2UIContext,
    history_length: int | None = None,
    history_scope: HistoryScope = "context",
    task_ids_by_start_id: dict[str, str] | None = None,
    turn: list[object] | None = None,
    v1: bool = False,
) -> dict[str, Any]:
    messages = result.get("messages", []) or []
    thread_history = _convert_messages_to_a2a_format(
        messages,
        task_id,
        context_id,
        history_length=history_length,
        history_scope=history_scope,
        a2ui=a2ui,
        task_ids_by_start_id=task_ids_by_start_id,
        v1=v1,
    )

    base_task: dict[str, Any] = {
        "kind": "task",
        "id": task_id,
        "contextId": context_id,
    }
    if history_length != 0:
        base_task["history"] = thread_history

    if _is_cancel_error(result.get("__error__")):
        base_task["status"] = {
            "state": "TASK_STATE_CANCELED",
            "timestamp": datetime.now(UTC).isoformat(),
        }
    elif "__error__" in result:
        base_task["status"] = {
            "state": "TASK_STATE_FAILED",
            "message": {
                "kind": "message",
                "role": "ROLE_AGENT",
                "parts": [
                    {
                        "kind": "text",
                        "text": f"Error executing assistant: {result['__error__']['error']}",
                    },
                ],
                "messageId": str(uuid.uuid4()),
                "taskId": task_id,
                "contextId": context_id,
            },
        }
    elif "__interrupt__" in result:
        base_task["status"] = {
            "state": "TASK_STATE_INPUT_REQUIRED",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        base_task["artifacts"] = [_create_interrupt_artifact(result["__interrupt__"])]
    else:
        base_task["status"] = {
            "state": "TASK_STATE_COMPLETED",
            "timestamp": datetime.now(UTC).isoformat(),
        }
        base_task["artifacts"] = [
            _create_response_artifact(
                _extract_a2a_response(result, a2ui=a2ui, turn=turn),
                assistant_id,
            ),
        ]

    return {"result": {"task": base_task}}


# ============================================================================
# Main A2A Endpoint Handler
# ============================================================================


def handle_get_request() -> Response:
    """Handle HTTP GET requests (streaming not currently supported).

    Returns:
        405 Method Not Allowed
    """
    return Response(status_code=405)


def handle_delete_request() -> Response:
    """Handle HTTP DELETE requests (session termination not currently supported).

    Returns:
        404 Not Found
    """
    return Response(status_code=405)


async def handle_post_request(request: ApiRequest, assistant_id: str) -> Response:
    """Handle HTTP POST requests containing JSON-RPC messages.

    Args:
        request: The incoming HTTP request
        assistant_id: The assistant ID from the URL path

    Returns:
        JSON-RPC response
    """
    body = await request.body()

    try:
        message = meteorjson.loads(body)
    except meteorjson.JSONDecodeError:
        # JSON-RPC 2.0: Parse error (-32700) - Invalid JSON was received
        return create_jsonrpc_error_response(
            ERROR_CODE_PARSE_ERROR,
            "Invalid JSON payload",
        )

    if not isinstance(message, dict):
        # JSON-RPC 2.0: Invalid Request (-32600) - Not a valid Request object
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_REQUEST,
            "Invalid message format: expected object",
        )

    if message.get("jsonrpc") != "2.0":
        # JSON-RPC 2.0: Invalid Request (-32600) - Missing or invalid jsonrpc version
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_REQUEST,
            "Invalid JSON-RPC message: missing or invalid jsonrpc version",
            message.get("id"),
        )

    # Route based on message type
    id_ = message.get("id")
    method = message.get("method")

    # Backward-compat: normalize old A2A v0.x method names to v1.0 names.
    # The official a2a-sdk (0.3.x) still sends old names.
    _METHOD_ALIASES: dict[str, str] = {
        "message/send": "SendMessage",
        "message/stream": "SendStreamingMessage",
        "tasks/get": "GetTask",
        "tasks/cancel": "CancelTask",
    }
    if isinstance(method, str) and method in _METHOD_ALIASES:
        # Slash method names are spec-standard; convert response to spec format
        request.state.a2a_spec_format = True
        method = _METHOD_ALIASES[method]
        message = {**message, "method": method}
    else:
        request.state.a2a_spec_format = False

    # Validate id type: JSON-RPC 2.0 requires id to be String, Number, or Null
    # Objects and arrays are not valid id types
    if id_ is not None and not isinstance(id_, (str, int, float)):
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_REQUEST,
            "Invalid JSON-RPC request: 'id' must be a string, number, or null",
            None,  # Can't echo back invalid id
        )

    version = (request.headers.get("A2A-Version") or "").strip() or "0.3"
    parsed_version = re.fullmatch(r"([0-9]+)\.([0-9]+)(?:\.[0-9]+)?", version)
    negotiated_version = ".".join(parsed_version.groups()) if parsed_version is not None else None
    if negotiated_version not in ("0.3", "1.0"):
        logger.debug("Unsupported A2A version", a2a_version=version[:64])
        return create_jsonrpc_error_response(
            ERROR_CODE_VERSION_NOT_SUPPORTED,
            "Unsupported A2A version. Supported versions: 0.3, 1.0",
            message.get("id"),
        )
    request.state.a2a_v1_format = negotiated_version == "1.0"

    # Validate method type: JSON-RPC 2.0 requires method to be a String
    # Per A2A TCK, invalid method type returns "Method Not Found" (-32601)
    if method is not None and not isinstance(method, str):
        return create_jsonrpc_error_response(
            ERROR_CODE_METHOD_NOT_FOUND,
            "Method not found: method must be a string",
            id_ if isinstance(id_, (str, int, float, type(None))) else None,
        )

    # Validate method is a known A2A method
    known_methods = {
        "SendMessage",
        "SendStreamingMessage",
        "GetTask",
        "CancelTask",
        "ListTasks",
        "GetExtendedAgentCard",
    }
    if method is not None and method not in known_methods:
        return create_jsonrpc_error_response(
            ERROR_CODE_METHOD_NOT_FOUND,
            f"Method not found: {method}",
            id_,
        )

    params = message.get("params", {})
    if method in ("SendMessage", "SendStreamingMessage"):
        if not isinstance(params, dict):
            return create_jsonrpc_error_response(
                ERROR_CODE_INVALID_PARAMS,
                "Invalid params: must be an object",
                id_,
            )
        msg = params.get("message")
        if not msg or not isinstance(msg, dict):
            return create_jsonrpc_error_response(
                ERROR_CODE_INVALID_PARAMS,
                "Missing or invalid 'message' in params",
                id_,
            )

    if method in (
        "SendMessage",
        "SendStreamingMessage",
    ):
        try:
            parts = normalize_parts(
                params["message"].get("parts", []),
                v1=request.state.a2a_v1_format,
            )
        except ValueError as exc:
            return create_jsonrpc_error_response(
                ERROR_CODE_INVALID_PARAMS,
                str(exc),
                id_,
            )
        message = {
            **message,
            "params": {**params, "message": {**params["message"], "parts": parts}},
        }

    accept_header = request.headers.get("Accept") or ""
    if method == "SendStreamingMessage":
        if not _accepts_media_type(accept_header, "text/event-stream"):
            return create_error_response(
                "Accept header must include text/event-stream for streaming",
                400,
            )
    else:
        if not _accepts_media_type(accept_header, "application/json"):
            return create_error_response(
                "Accept header must include application/json",
                400,
            )

    if id_ is not None and method:
        # JSON-RPC request: has id and method
        return await handle_jsonrpc_request(
            request,
            cast("JsonRpcRequest", message),
            assistant_id,
        )
    elif id_ is not None and ("result" in message or "error" in message):
        # JSON-RPC response: has id plus result or error (not expected in A2A server context)
        return handle_jsonrpc_response()
    elif id_ is not None:
        # Has id but no method and not a valid response - Invalid Request
        # JSON-RPC 2.0: Request objects MUST have a "method" member
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_REQUEST,
            "Invalid JSON-RPC request: missing 'method' field",
            id_,
        )
    else:
        # JSON-RPC 2.0: Invalid Request (-32600) - Neither request nor notification
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_REQUEST,
            "Invalid message format: must be a JSON-RPC request or notification",
        )


def create_error_response(message: str, status_code: int) -> Response:
    """Create a JSON error response.

    Args:
        message: Error message
        status_code: HTTP status code

    Returns:
        JSON error response
    """
    return Response(
        content=meteorjson.dumps({"error": message}),
        status_code=status_code,
        media_type="application/json",
    )


def create_jsonrpc_error_response(
    code: int,
    message: str,
    id: str | int | float | None = None,
) -> Response:
    """Create a JSON-RPC 2.0 error response.

    Per JSON-RPC 2.0 spec, error responses MUST have HTTP 200 status.
    The error is conveyed in the response body, not via HTTP status code.

    Args:
        code: JSON-RPC error code (e.g., -32700 for parse error)
        message: Human-readable error message
        id: Request ID (None for parse errors where id couldn't be determined)

    Returns:
        JSON-RPC 2.0 compliant error response with HTTP 200 status
    """
    return JSONResponse(
        {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}},
    )


def _accepts_media_type(accept_header: str, media_type: str) -> bool:
    """Return True if the Accept header allows the provided media type."""
    if not accept_header:
        return False

    target = media_type.lower()
    for media_range in accept_header.split(","):
        value = media_range.strip().lower()
        if not value:
            continue
        candidate = value.split(";", 1)[0].strip()
        if candidate == "*/*" or candidate == target:
            return True
        if candidate.endswith("/*"):
            type_prefix = candidate.split("/", 1)[0]
            if target.startswith(f"{type_prefix}/"):
                return True
    return False


# ============================================================================
# JSON-RPC Message Handlers
# ============================================================================


async def handle_jsonrpc_request(
    request: ApiRequest,
    message: JsonRpcRequest,
    assistant_id: str,
) -> Response:
    """Handle JSON-RPC requests with A2A methods.

    Args:
        request: The HTTP request
        message: Parsed JSON-RPC request
        assistant_id: The assistant ID from the URL path

    Returns:
        JSON-RPC response
    """
    try:
        assistant_id = str(uuid.UUID(assistant_id))
    except ValueError:
        return create_jsonrpc_error_response(
            ERROR_CODE_INVALID_PARAMS,
            "Invalid assistant ID: must be a UUID",
            message["id"],
        )
    method = message["method"]
    params = message.get("params", {})
    # Route to appropriate A2A method handler
    if method == "SendStreamingMessage":
        return await handle_message_stream(request, params, assistant_id, message["id"])
    elif method == "SendMessage":
        result_or_error = await handle_message_send(request, params, assistant_id)
    elif method == "GetTask":
        result_or_error = await handle_tasks_get(request, params, assistant_id)
    elif method == "CancelTask":
        result_or_error = await handle_tasks_cancel(request, params, assistant_id)
    elif method == "ListTasks":
        result_or_error = await handle_list_tasks(request, params, assistant_id)
    elif method == "GetExtendedAgentCard":
        result_or_error = await handle_get_extended_card(request, assistant_id)
    else:
        result_or_error = {
            "error": {
                "code": ERROR_CODE_METHOD_NOT_FOUND,
                "message": f"Method not found: {method}",
            },
        }

    response_keys = set(result_or_error.keys())
    if not (response_keys == {"result"} or response_keys == {"error"}):
        raise AssertionError(
            "Internal server error. Invalid response format in A2A implementation",
        )

    response_body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": message["id"],
        **result_or_error,
    }
    if getattr(request.state, "a2a_v1_format", False):
        response_body = to_v1_response(response_body)
    elif getattr(request.state, "a2a_spec_format", False):
        response_body = _to_spec_format(response_body)
    return JSONResponse(response_body)


def handle_jsonrpc_response() -> Response:
    """Handle JSON-RPC responses (not expected in server context).

    Args:
        message: Parsed JSON-RPC response

    Returns:
        202 Accepted acknowledgement
    """
    return Response(status_code=202)


# ============================================================================
# A2A Method Implementations
# ============================================================================


async def handle_message_send(
    request: ApiRequest,
    params: dict[str, Any],
    assistant_id: str,
) -> dict[str, Any]:
    """Handle message/send requests to create or continue tasks.

    This method:
    1. Accepts A2A Messages containing text/file/data parts
    2. Maps to LangGraph assistant execution
    3. Returns Task objects with status and results

    Args:
        request: HTTP request for auth/headers
        params: A2A MessageSendParams
        assistant_id: The target assistant ID from the URL

    Returns:
        {"result": Task} or {"error": JsonRpcErrorObject}
    """
    client = _client()
    context_id: str | None
    run_context = params.get("context")

    try:
        configuration = params.get("configuration")
        if configuration is None:
            configuration = {}
        if not isinstance(configuration, dict):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Invalid params: 'configuration' must be an object",
                },
            }
        for field in ("returnImmediately", "blocking"):
            if configuration.get(field) is not None and not isinstance(
                configuration[field],
                bool,
            ):
                return {
                    "error": {
                        "code": ERROR_CODE_INVALID_PARAMS,
                        "message": f"Invalid params: '{field}' must be a boolean",
                    },
                }
        return_immediately = configuration.get("returnImmediately")
        if return_immediately is None:
            return_immediately = configuration.get("blocking") is False
        history_length = configuration.get("historyLength")
        if history_error := _validate_history_length(history_length):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": history_error,
                },
            }
        history_scope, history_scope_error = _resolve_history_scope(
            configuration,
            request.headers,
        )
        if history_scope_error:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": history_scope_error,
                },
            }

        message = params.get("message")
        if not message:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing 'message' in params",
                },
            }

        message_id = message.get("messageId")
        if not message_id:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing required 'messageId' in message",
                },
            }

        role = message.get("role")
        if not role:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing required 'role' in message",
                },
            }

        parts = message.get("parts", [])
        if not isinstance(parts, list):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Invalid params: 'parts' must be an array",
                },
            }
        if not parts:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Message must contain at least one part",
                },
            }

        try:
            assistant = await _get_assistant(assistant_id, request.headers)
            await _validate_supports_messages(assistant, request.headers, parts)
        except ValueError as e:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": str(e),
                },
            }

        requested_context_id = message.get("contextId")
        existing_task_id = message.get("taskId")
        if requested_context_id is not None and not isinstance(
            requested_context_id,
            str,
        ):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "contextId must be a string",
                },
            }
        if existing_task_id is not None and not isinstance(existing_task_id, str):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "taskId must be a string",
                },
            }

        if existing_task_id is None:
            context_id = requested_context_id or str(uuid.uuid4())
            task_id = None
            task_start_id = str(uuid7())
            task_ids_by_start_id: dict[str, str] = {}
            a2ui_mime_type = A2UI_MIME_TYPE
        else:
            task = await _resolve_task(
                client,
                task_id=existing_task_id,
                context_id=requested_context_id,
                assistant_id=assistant_id,
                headers=request.headers,
            )
            if task is None:
                return {
                    "error": {
                        "code": ERROR_CODE_TASK_NOT_FOUND,
                        "message": f"Task not found: {existing_task_id}",
                    },
                }
            if task.state in _TERMINAL_TASK_STATES:
                return {
                    "error": {
                        "code": ERROR_CODE_UNSUPPORTED_OPERATION,
                        "message": "A terminal task cannot accept another message",
                    },
                }
            context_id = task.context_id
            task_id = task.task_id
            task_start_id = None
            task_ids_by_start_id = task.task_ids_by_start_id
            a2ui_mime_type = _a2ui_context_for_run(task.run).mime_type

        # Process A2A message parts into LangChain messages format
        try:
            a2ui = _a2ui_message_context(
                params,
                assistant,
                request.headers,
                default_mime_type=a2ui_mime_type,
            )
            message_role = _normalize_input_role(message.get("role", "ROLE_USER"))
            input_content = _process_a2a_message_parts(
                parts,
                message_role,
                message_id,
                a2ui=a2ui,
                task_id=task_id,
                task_start_id=task_start_id,
            )
        except A2UIValidationError as e:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": str(e),
                },
            }
        except ValueError as e:
            return {
                "error": {
                    "code": ERROR_CODE_CONTENT_TYPE_NOT_SUPPORTED,
                    "message": str(e),
                },
            }

        # Extract and validate command (LangGraph extension for resuming interrupts)
        command, command_error = _extract_and_validate_command(
            message,
            requested_context_id,
        )
        if command_error:
            return {"error": command_error}
        if command is not None and command.get("resume") and existing_task_id is None:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "taskId is required when resuming a task",
                },
            }
        if command is None:
            (
                command,
                command_error,
                input_content,
            ) = await _maybe_promote_resume_to_command(
                client=client,
                parts=parts,
                context_id=context_id if existing_task_id else requested_context_id,
                task_id=existing_task_id,
                input_content=input_content,
                headers=request.headers,
            )
            if command_error:
                return {"error": command_error}

        if existing_task_id is not None and command is None:
            await logger.awarning(
                "User requested to resume a task without specifying a Command.",
                task_id=existing_task_id,
            )

        run_metadata = _a2a_run_metadata(
            assistant,
            a2ui,
            task_id=task_id,
            task_start_id=task_start_id,
        )
        if return_immediately:
            try:
                run = await client.runs.create(
                    thread_id=context_id,
                    assistant_id=assistant_id,
                    input=input_content,
                    command=command,
                    context=run_context,
                    metadata=run_metadata,
                    if_not_exists="create",
                    headers=request.headers,
                )
            except Exception as e:
                error_response = _map_runs_create_error_to_rpc(
                    e,
                    assistant_id,
                    context_id,
                )
                if error_response.get("error", {}).get("code") == ERROR_CODE_INTERNAL_ERROR:
                    raise
                return error_response
            context_id = str(run["thread_id"])
            if task_id is None:
                task_id = _make_task_id(context_id, str(run["run_id"]))
            immediate_task: dict[str, Any] = {
                "kind": "task",
                "id": task_id,
                "contextId": context_id,
                "status": {
                    "state": _task_state_for_run(run),
                    "timestamp": _run_timestamp(run),
                },
            }
            if history_length is not None and history_length != 0:
                run_messages = await _load_run_messages(
                    context_id,
                    str(run["run_id"]),
                    request.headers,
                )
                if not run_messages.messages:
                    run_messages = RunMessages(input_content.get("messages", []), 0)
                if task_start_id:
                    task_ids_by_start_id.setdefault(task_start_id, task_id)
                immediate_task["history"] = _convert_messages_to_a2a_format(
                    run_messages.stamped(task_id),
                    task_id,
                    context_id,
                    history_length=history_length,
                    history_scope=history_scope,
                    a2ui=a2ui,
                    task_ids_by_start_id=task_ids_by_start_id,
                    v1=getattr(getattr(request, "state", None), "a2a_v1_format", False),
                )
            return {"result": {"task": immediate_task}}

        # runs.wait subscribes to the run before creating it, so a cancel that lands
        # right after the run starts still reaches this call; a create followed by a
        # join starts listening too late and misses it.
        created: list[RunCreateMetadata] = []
        try:
            result = cast(
                "dict[str, Any]",
                await client.runs.wait(
                    thread_id=context_id,
                    assistant_id=assistant_id,
                    input=input_content,
                    command=command,
                    context=run_context,
                    metadata=run_metadata,
                    if_not_exists="create",
                    raise_error=False,
                    on_run_created=created.append,
                    headers=request.headers,
                ),
            )
        except Exception as e:
            error_response = _map_runs_create_error_to_rpc(e, assistant_id, context_id)
            if error_response.get("error", {}).get("code") == ERROR_CODE_INTERNAL_ERROR:
                raise
            return error_response
        run_id = str(created[0]["run_id"])
        if task_id is None:
            task_id = _make_task_id(context_id, run_id)

        if existing_task_id is None:
            try:
                runs = await _list_context_runs(
                    client,
                    context_id=context_id,
                    headers=request.headers,
                )
                task_ids_by_start_id = _task_ids_by_start_id(
                    runs,
                    context_id,
                    assistant_id,
                )
            except Exception:
                await logger.awarning(
                    "Failed to resolve A2A history provenance",
                    context_id=context_id,
                    exc_info=True,
                )
            if task_start_id:
                task_ids_by_start_id.setdefault(task_start_id, task_id)

        data_only_input = command is None and "messages" not in input_content
        turn = None
        if data_only_input or (
            history_scope == "task" and history_length != 0 and "messages" not in input_content
        ):
            run_messages = await _load_run_messages(context_id, run_id, request.headers)
            result = {**result, "messages": run_messages.stamped(task_id)}
            if data_only_input:
                turn = run_messages.added

        return await _create_task_response(
            task_id=task_id,
            context_id=context_id,
            result=result,
            assistant_id=assistant_id,
            history_length=history_length,
            history_scope=history_scope,
            a2ui=a2ui,
            task_ids_by_start_id=task_ids_by_start_id,
            turn=turn,
            v1=getattr(getattr(request, "state", None), "a2a_v1_format", False),
        )

    except InvalidAgentResponseError as e:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                "message": str(e),
            },
        }
    except Exception:
        logger.exception(f"Error in message/send for assistant {assistant_id}")
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }


async def _latest_messages(
    context_id: str,
    metadata: dict[str, str],
    headers: Headers,
) -> list[Any] | None:
    history = await get_client().threads.get_history(
        context_id,
        limit=1,
        metadata=metadata,
        headers=headers,
    )
    return (history[0]["values"].get("messages") or []) if history else None


async def _load_run_messages(
    context_id: str,
    run_id: str,
    headers: Headers,
) -> RunMessages:
    messages, before = await asyncio.gather(
        _latest_messages(context_id, {"run_id": run_id}, headers),
        _latest_messages(context_id, {"run_id": run_id, "source": "input"}, headers),
    )
    if messages is None:
        return RunMessages([], None)
    if before is None:
        return RunMessages(messages, None)
    return RunMessages.between(before, messages)


async def _get_historical_messages_for_task(
    context_id: str,
    task_run_id: str,
    request_headers: Headers,
    *,
    task_id: str,
) -> list[Any]:
    run_messages = await _load_run_messages(context_id, task_run_id, request_headers)
    return run_messages.stamped(task_id)


async def handle_tasks_get(
    request: ApiRequest,
    params: dict[str, Any],
    assistant_id: str,
) -> dict[str, Any]:
    """Handle tasks/get requests to retrieve task status.

    This method:
    1. Accepts task ID from params
    2. Maps to LangGraph run/thread status
    3. Returns current Task state and results

    Args:
        request: HTTP request for auth/headers
        params: A2A TaskQueryParams containing task ID

    Returns:
        {"result": Task} or {"error": JsonRpcErrorObject}
    """
    client = _client()

    try:
        task_id_raw = params.get("id")
        context_id_param = params.get("contextId")
        history_length = params.get("historyLength")
        history_scope, history_scope_error = _resolve_history_scope(
            params,
            request.headers,
        )

        if not task_id_raw:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing required parameter: id (task_id)",
                },
            }
        if not isinstance(task_id_raw, str) or (
            context_id_param is not None and not isinstance(context_id_param, str)
        ):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Task id and contextId must be strings",
                },
            }

        task = await _resolve_task(
            client,
            task_id=task_id_raw,
            context_id=context_id_param,
            assistant_id=assistant_id,
            headers=request.headers,
        )
        if task is None:
            location = f" in context '{context_id_param}'" if context_id_param else ""
            return {
                "error": {
                    "code": ERROR_CODE_TASK_NOT_FOUND,
                    "message": f"Task not found: {task_id_raw}{location}",
                },
            }

        # Keep original task_id for A2A response (preserve what was sent/received)
        task_id = task.task_id
        context_id = task.context_id
        run_info = task.run

        if history_error := _validate_history_length(history_length):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": history_error,
                },
            }
        if history_scope_error:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": history_scope_error,
                },
            }

        lg_status = run_info.get("status", "unknown")
        a2a_state = task.state

        if a2a_state in ("TASK_STATE_COMPLETED", "TASK_STATE_INPUT_REQUIRED"):
            states, before = await asyncio.gather(
                get_client().threads.get_history(
                    context_id,
                    limit=1,
                    metadata={"run_id": str(run_info["run_id"])},
                    headers=request.headers,
                ),
                _latest_messages(
                    context_id,
                    {"run_id": str(run_info["run_id"]), "source": "input"},
                    request.headers,
                ),
            )
            result = dict(states[0]["values"]) if states else {}
            messages = result.get("messages", []) or []
            run_messages = (
                RunMessages.between(before, messages)
                if before is not None
                else RunMessages(messages, None)
            )
            if "messages" in result:
                result["messages"] = run_messages.stamped(task_id)
            if a2a_state == "TASK_STATE_INPUT_REQUIRED":
                result["__interrupt__"] = states[0].get("interrupts", []) if states else []
            response = await _create_task_response(
                task_id=task_id,
                context_id=context_id,
                result=result,
                assistant_id=assistant_id,
                a2ui=_a2ui_context_for_run(run_info),
                history_length=history_length,
                history_scope=history_scope,
                task_ids_by_start_id=task.task_ids_by_start_id,
                turn=run_messages.added,
                v1=getattr(getattr(request, "state", None), "a2a_v1_format", False),
            )
            task_response = response["result"]["task"]
            task_response["status"]["timestamp"] = task.status_timestamp
            return {"result": task_response}

        thread_history = []
        if history_length != 0:
            try:
                task_run_id = run_info.get("run_id")
                messages = await _get_historical_messages_for_task(
                    context_id,
                    task_run_id,
                    request.headers,
                    task_id=task_id,
                )
                thread_history = _convert_messages_to_a2a_format(
                    messages,
                    task_id,
                    context_id,
                    history_length=history_length,
                    history_scope=history_scope,
                    a2ui=_a2ui_context_for_run(run_info),
                    task_ids_by_start_id=task.task_ids_by_start_id,
                    v1=getattr(getattr(request, "state", None), "a2a_v1_format", False),
                )
            except A2UIValidationError:
                raise
            except InvalidAgentResponseError as e:
                return {
                    "error": {
                        "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                        "message": str(e),
                    },
                }
            except Exception as e:
                await logger.aexception(
                    f"Failed to get thread state for tasks/get: {e}",
                )

        # Build the A2A Task response
        task_response: dict[str, Any] = {
            "kind": "task",
            "id": task_id,
            "contextId": context_id,
            "status": {
                "state": a2a_state,
                "timestamp": task.status_timestamp,
            },
        }
        if history_length != 0:
            task_response["history"] = thread_history

        if a2a_state == "TASK_STATE_FAILED":
            task_response["status"]["message"] = {
                "kind": "message",
                "role": "ROLE_AGENT",
                "parts": [
                    {"kind": "text", "text": f"Task failed with status: {lg_status}"},
                ],
                "messageId": str(uuid.uuid4()),
                "taskId": task_id,
            }

        return {"result": task_response}

    except InvalidAgentResponseError as e:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                "message": str(e),
            },
        }
    except Exception as e:
        await logger.aexception(
            f"Error in tasks/get for task {params.get('id')}: {e!s}",
            exc_info=True,
        )
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }


async def handle_tasks_cancel(
    request: ApiRequest,
    params: dict[str, Any],
    assistant_id: str,
) -> dict[str, Any]:
    """Handle tasks/cancel requests to cancel running tasks.

    This method:
    1. Accepts task ID from params
    2. Checks if the task exists
    3. Cancels the run if it's pending/running
    4. Returns the Task with state "canceled"

    Args:
        request: HTTP request for auth/headers
        params: A2A TaskIdParams containing task ID

    Returns:
        {"result": Task} or {"error": JsonRpcErrorObject}
    """
    client = _client()

    task_id_raw = params.get("id")
    context_id_param = params.get("contextId")

    if not task_id_raw:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": "Missing required parameter: id (task_id)",
            },
        }
    if not isinstance(task_id_raw, str) or (
        context_id_param is not None and not isinstance(context_id_param, str)
    ):
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": "Task id and contextId must be strings",
            },
        }

    try:
        task = await _resolve_task(
            client,
            task_id=task_id_raw,
            context_id=context_id_param,
            assistant_id=assistant_id,
            headers=request.headers,
        )
    except Exception:
        logger.exception("Failed to resolve A2A task for cancellation")
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Failed to check task status",
            },
        }

    if task is None:
        return {
            "error": {
                "code": ERROR_CODE_TASK_NOT_FOUND,
                "message": f"Task not found: {task_id_raw}",
            },
        }

    if task.state in _TERMINAL_TASK_STATES:
        return {
            "error": {
                "code": ERROR_CODE_TASK_NOT_CANCELABLE,
                "message": "Task is not cancelable in its current state",
            },
        }

    marker_run_id: str | None = None
    try:
        run_id = str(task.run["run_id"])
        if task.state == "TASK_STATE_INPUT_REQUIRED":
            canonical_task_id = _task_id_for_run(task.context_id, task.run)
            marker_a2a = {**_run_a2a_metadata(task.run), "task_id": canonical_task_id}
            marker = await client.runs.create(
                thread_id=task.context_id,
                assistant_id=assistant_id,
                metadata={"a2a": marker_a2a},
                # Keep the marker pending until it is persisted as canceled below.
                after_seconds=3600,
                headers=request.headers,
            )
            marker_run_id = str(marker["run_id"])
            await client.runs.cancel(
                thread_id=task.context_id,
                run_id=marker_run_id,
                wait=True,
                action="interrupt",
                headers=request.headers,
            )
            await client.threads.update_state(
                task.context_id,
                None,
                as_node="__end__",
                headers=request.headers,
            )
        elif task.run.get("status") not in {"pending", "running"}:
            return {
                "error": {
                    "code": ERROR_CODE_TASK_NOT_CANCELABLE,
                    "message": "Task has no active run to cancel",
                },
            }
        else:
            await client.runs.cancel(
                thread_id=task.context_id,
                run_id=run_id,
                wait=True,
                action="interrupt",
                headers=request.headers,
            )
    except Exception as e:
        if marker_run_id is not None:
            try:
                await client.runs.delete(
                    task.context_id,
                    marker_run_id,
                    headers=request.headers,
                )
            except Exception:
                logger.exception(
                    "Failed to roll back A2A cancellation marker",
                    task_id=task_id_raw,
                    marker_run_id=marker_run_id,
                )
        await logger.aerror(
            "Failed to cancel A2A task",
            task_id=task_id_raw,
            exc_info=True,
        )
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": f"Failed to cancel task: {e!s}",
            },
        }

    # Return the canceled task
    task_response = {
        "kind": "task",
        "id": task_id_raw,
        "contextId": task.context_id,
        "status": {
            "state": "TASK_STATE_CANCELED",
            "timestamp": datetime.now(UTC).isoformat(),
            "message": {
                "kind": "message",
                "role": "ROLE_AGENT",
                "parts": [{"kind": "text", "text": "Task was canceled"}],
                "messageId": str(uuid.uuid4()),
                "taskId": task_id_raw,
            },
        },
    }

    return {"result": task_response}


async def handle_list_tasks(
    request: ApiRequest,
    params: dict[str, Any],
    assistant_id: str,
) -> dict[str, Any]:
    """Handle ListTasks requests to list tasks with filtering and pagination.

    Supports:
    - contextId filter (maps to thread_id)
    - status filter (A2A task state)
    - statusTimestampAfter filter (ISO 8601 timestamp)
    - pageSize / pageToken pagination
    - historyLength for including message history
    - includeArtifacts for including artifacts

    Args:
        request: HTTP request for auth/headers
        params: ListTasksParams

    Returns:
        {"result": ListTasksResult} or {"error": JsonRpcErrorObject}
    """
    # --- Validate params ---
    raw_page_size = params.get("pageSize")
    if raw_page_size is not None and (
        not isinstance(raw_page_size, int) or raw_page_size < 1 or raw_page_size > 100
    ):
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": "pageSize must be an integer between 1 and 100.",
            },
        }
    requested_page_size: int = raw_page_size if raw_page_size is not None else 50

    raw_history_length = params.get("historyLength")
    if history_error := _validate_history_length(raw_history_length):
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": history_error,
            },
        }
    history_length: int | None = raw_history_length
    history_scope, history_scope_error = _resolve_history_scope(params, request.headers)
    if history_scope_error:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": history_scope_error,
            },
        }

    valid_states = {
        "TASK_STATE_SUBMITTED",
        "TASK_STATE_WORKING",
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_INPUT_REQUIRED",
        "TASK_STATE_REJECTED",
        "TASK_STATE_AUTH_REQUIRED",
    }
    status_filter = params.get("status")
    # Normalize legacy state values (e.g. "completed" → "TASK_STATE_COMPLETED")
    if status_filter is not None and status_filter in _STATE_LEGACY_TO_V1:
        status_filter = _STATE_LEGACY_TO_V1[status_filter]
    if status_filter is not None and status_filter not in valid_states:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": f"Invalid status value: '{status_filter}'.",
            },
        }

    status_timestamp_after = params.get("statusTimestampAfter")
    if status_timestamp_after is not None:
        try:
            if isinstance(status_timestamp_after, str):
                datetime.fromisoformat(status_timestamp_after.replace("Z", "+00:00"))
            else:
                raise ValueError("Not a string")
        except ValueError, TypeError:
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "statusTimestampAfter must be a valid ISO 8601 timestamp.",
                },
            }

    page_token = params.get("pageToken")
    if page_token is not None:
        if not isinstance(page_token, str):
            return {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "pageToken must be a string.",
                },
            }
        # Our page tokens are numeric offsets; reject non-numeric tokens
        if page_token != "":
            try:
                int(page_token)
            except ValueError, TypeError:
                return {
                    "error": {
                        "code": ERROR_CODE_INVALID_PARAMS,
                        "message": "Invalid pageToken.",
                    },
                }

    include_artifacts = params.get("includeArtifacts", False)
    context_id = params.get("contextId")
    if context_id is not None and not isinstance(context_id, str):
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": "contextId must be a string.",
            },
        }

    client = _client()

    try:
        # Determine which threads to search
        if context_id is not None:
            try:
                thread = await client.threads.get(context_id, headers=request.headers)
            except Exception as exc:
                if _http_status_code(exc) not in {400, 404, 422}:
                    raise
                threads = []
            else:
                threads = [thread]
        else:
            threads = await client.threads.search(
                limit=_A2A_CONTEXT_SEARCH_LIMIT,
                headers=request.headers,
            )

        # ponytail: runs are thread-scoped; bounded fan-out is the smallest safe
        # option until the core API supports bulk run searches across threads.
        semaphore = asyncio.Semaphore(_A2A_LIST_CONCURRENCY)

        async def list_thread_runs(thread: dict[str, Any]) -> list[dict[str, Any]]:
            tid = str(thread["thread_id"])
            async with semaphore:
                try:
                    return await _list_context_runs(
                        client,
                        context_id=tid,
                        headers=request.headers,
                    )
                except Exception as exc:
                    if _http_status_code(exc) in {401, 403}:
                        raise
                    await logger.awarning(
                        "Failed to list runs for A2A context",
                        context_id=tid,
                        exc_info=True,
                    )
                    return []

        runs_by_thread = await asyncio.gather(
            *(list_thread_runs(thread) for thread in threads),
        )

        # Collect all tasks from matching threads.
        tasks_by_id: dict[str, dict[str, Any]] = {}
        seen_task_ids: set[str] = set()
        a2ui_by_task_id: dict[str, A2UIContext] = {}
        run_id_by_task_id: dict[str, str] = {}
        task_ids_by_start_id_by_context: dict[str, dict[str, str]] = {}
        for thread, runs in zip(threads, runs_by_thread, strict=True):
            tid = str(thread["thread_id"])
            context_latest_run_id = _latest_run_id(runs)
            task_ids_by_start_id_by_context[tid] = _task_ids_by_start_id(
                runs,
                tid,
                assistant_id,
            )
            for run in _runs_for_assistant(runs, assistant_id):
                task_id = _task_id_for_run(tid, run)
                if task_id in seen_task_ids:
                    continue
                seen_task_ids.add(task_id)
                a2a_state = _task_state_for_run(
                    run,
                    thread if str(run.get("run_id")) == context_latest_run_id else None,
                )

                if status_filter and a2a_state != status_filter:
                    continue

                timestamp = _run_timestamp(run)

                if status_timestamp_after and timestamp:
                    try:
                        if timestamp < status_timestamp_after:
                            continue
                    except TypeError, ValueError:
                        pass

                task: dict[str, Any] = {
                    "kind": "task",
                    "id": task_id,
                    "contextId": tid,
                    "status": {
                        "state": a2a_state,
                        "timestamp": timestamp,
                    },
                }

                if not include_artifacts:
                    task["artifacts"] = []

                tasks_by_id[task_id] = task
                a2ui_by_task_id[task_id] = _a2ui_context_for_run(run)
                run_id_by_task_id[task_id] = str(run["run_id"])

        # Sort by timestamp descending (newest first)
        all_tasks = list(tasks_by_id.values())
        all_tasks.sort(
            key=lambda t: t["status"].get("timestamp", ""),
            reverse=True,
        )

        total_size = len(all_tasks)
        offset = int(page_token) if page_token else 0

        page_tasks = all_tasks[offset : offset + requested_page_size]
        if history_length != 0:

            async def populate_history(task: dict[str, Any]) -> None:
                messages = await _get_historical_messages_for_task(
                    task["contextId"],
                    run_id_by_task_id[task["id"]],
                    request.headers,
                    task_id=task["id"],
                )
                task["history"] = _convert_messages_to_a2a_format(
                    messages,
                    task["id"],
                    task["contextId"],
                    history_length=history_length,
                    history_scope=history_scope,
                    a2ui=a2ui_by_task_id[task["id"]],
                    task_ids_by_start_id=task_ids_by_start_id_by_context.get(
                        task["contextId"],
                    ),
                    v1=getattr(getattr(request, "state", None), "a2a_v1_format", False),
                )

            await asyncio.gather(*(populate_history(task) for task in page_tasks))

        next_offset = offset + len(page_tasks)
        next_page_token = str(next_offset) if next_offset < total_size else ""

        return {
            "result": {
                "tasks": page_tasks,
                "totalSize": total_size,
                "pageSize": len(page_tasks) if page_tasks else 0,
                "nextPageToken": next_page_token,
            },
        }

    except InvalidAgentResponseError as e:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                "message": str(e),
            },
        }
    except Exception:
        logger.exception("Error in ListTasks")
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }


async def handle_get_extended_card(
    request: ApiRequest,
    assistant_id: str,
) -> dict[str, Any]:
    """Handle agent/getAuthenticatedExtendedCard requests.

    Returns the agent card as the "extended" card. Since we don't have
    auth differentiation, this returns the same card as the public one.

    Args:
        request: HTTP request for auth/headers
        assistant_id: The target assistant ID

    Returns:
        {"result": AgentCard} or {"error": JsonRpcErrorObject}
    """
    try:
        agent_card = await generate_agent_card(request, assistant_id)
        return {"result": agent_card}
    except ValueError as e:
        return {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": str(e),
            },
        }
    except Exception:
        logger.exception(f"Error generating extended agent card for {assistant_id}")
        return {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }


# ============================================================================
# Agent Card Generation
# ============================================================================


def _validate_agent_card_modes(
    value: Any,
    *,
    field: str,
    default: tuple[str, ...],
) -> list[str]:
    """Validate one optional assistant A2A media-mode override."""

    if value is None:
        return list(default)
    if not isinstance(value, list) or not value:
        raise ValueError(
            f"Assistant metadata.a2a.{field} must be a non-empty array of strings.",
        )

    modes: list[str] = []
    for mode in value:
        if not isinstance(mode, str) or not mode.strip():
            raise ValueError(
                f"Assistant metadata.a2a.{field} must be a non-empty array of strings.",
            )
        modes.append(mode.strip())
    return modes


def _resolve_agent_card_modes(
    assistant: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Resolve per-assistant A2A modes with backward-compatible defaults."""

    metadata = assistant.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("Assistant metadata must be an object.")

    a2a_metadata = metadata.get("a2a")
    if a2a_metadata is None:
        return list(_DEFAULT_A2A_INPUT_MODES), list(_DEFAULT_A2A_OUTPUT_MODES)
    if not isinstance(a2a_metadata, dict):
        raise ValueError("Assistant metadata.a2a must be an object.")

    return (
        _validate_agent_card_modes(
            a2a_metadata.get("input_modes"),
            field="input_modes",
            default=_DEFAULT_A2A_INPUT_MODES,
        ),
        _validate_agent_card_modes(
            a2a_metadata.get("output_modes"),
            field="output_modes",
            default=_DEFAULT_A2A_OUTPUT_MODES,
        ),
    )


async def generate_agent_card(request: ApiRequest, assistant_id: str) -> dict[str, Any]:
    """Generate A2A Agent Card for a specific assistant.

    Each LangGraph assistant becomes its own A2A agent with a dedicated
    agent card describing its individual capabilities and skills.

    Args:
        request: HTTP request for auth/headers
        assistant_id: The specific assistant ID to generate card for

    Returns:
        A2A AgentCard dictionary for the specific assistant
    """
    client = _client()

    assistant = await _get_assistant(assistant_id, request.headers)
    schemas = await client.assistants.get_schemas(assistant_id, headers=request.headers)

    # Extract schema information for metadata
    input_schema = schemas.get("input_schema") or schemas.get("state_schema") or {}
    properties = input_schema.get("properties", {})
    required = input_schema.get("required", [])

    assistant_name = assistant["name"]
    assistant_description = assistant.get("description") or f"{assistant_name} assistant"
    input_modes, output_modes = _resolve_agent_card_modes(assistant)
    extensions: list[dict[str, Any]] = [
        {
            "uri": HISTORY_SCOPE_EXTENSION_URI,
            "description": "Choose task-only or full-context response history",
            "required": False,
            "params": {
                "header": HISTORY_SCOPE_HEADER,
                "values": ["context", "task"],
                "default": "context",
                "methods": ["SendMessage", "GetTask", "ListTasks"],
            },
        },
    ]
    if _a2ui_enabled(assistant):
        if A2UI_MIME_TYPE not in input_modes:
            input_modes.append(A2UI_MIME_TYPE)
        if A2UI_MIME_TYPE not in output_modes:
            output_modes.append(A2UI_MIME_TYPE)
        extensions.append(
            {
                "uri": A2UI_EXTENSION_URI,
                "description": "Ability to render A2UI v0.9",
                "required": False,
                "params": {
                    "v0.9": {
                        "supportedCatalogIds": [],
                        "acceptsInlineCatalogs": False,
                    },
                },
            },
        )

    # For now, each assistant has one main skill - itself
    skills = [
        {
            "id": f"{assistant_id}-main",
            "name": f"{assistant_name} Capabilities",
            "description": assistant_description,
            "tags": ["assistant", "langgraph"],
            "examples": [],
            "inputModes": input_modes,
            "outputModes": output_modes,
            "metadata": {
                "inputSchema": {
                    "required": required,
                    "properties": sorted(properties.keys()),
                    "supportsA2A": "messages" in properties,
                },
            },
        },
    ]

    if USER_API_URL:
        base_url = USER_API_URL.rstrip("/")
    else:
        # Fallback to constructing from request
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.url.hostname or "localhost"
        port = request.url.port
        path = (
            request.url.path.removesuffix("/.well-known/agent-card.json")
            .removesuffix("/.well-known/agent.json")
            .removesuffix(f"/a2a/{assistant_id}")
        )
        if port and ((scheme == "http" and port != 80) or (scheme == "https" and port != 443)):
            base_url = f"{scheme}://{host}:{port}{path}"
        else:
            base_url = f"{scheme}://{host}{path}"
    agent_path = f"/a2a/{assistant_id}"

    agent_url = f"{base_url}{agent_path}"

    capabilities: dict[str, Any] = {
        "streaming": True,
        "pushNotifications": False,  # Not implemented yet
        "stateTransitionHistory": False,
    }
    capabilities["extensions"] = extensions

    return {
        "name": assistant_name,
        "description": assistant_description,
        "url": agent_url,
        "supportedInterfaces": [
            {
                "url": agent_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            },
        ],
        "capabilities": capabilities,
        "defaultInputModes": input_modes,
        "defaultOutputModes": output_modes,
        "skills": skills,
        "version": __version__,
    }


async def handle_agent_card_endpoint(request: ApiRequest) -> Response:
    """Serve Agent Card for a specific assistant.
    ---
    summary: Serve Agent Card for a specific assistant.
    description: >
        Serves the Agent Card for a specific assistant identified by the
        assistant_id query parameter. Falls back to the DEFAULT_A2A_ASSISTANT_ID
        env var when no query parameter is provided.
        Expected URL is /.well-known/agent-card.json?assistant_id=uuid
    """
    try:
        # Get assistant_id from query parameters, env var, or file fallback
        # The file fallback is used by run_a2a_tck.py for testing
        assistant_id = request.query_params.get("assistant_id")
        if not assistant_id:
            assistant_id = os.environ.get("DEFAULT_A2A_ASSISTANT_ID")
        if not assistant_id:
            tck_file = "/tmp/langgraph_tck_assistant_id"
            if os.path.exists(tck_file):
                with open(tck_file) as f:
                    assistant_id = f.read().strip()

        if not assistant_id:
            error_response = {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing required query parameter: assistant_id",
                },
            }
            return Response(
                content=meteorjson.dumps(error_response),
                status_code=400,
                media_type="application/json",
            )

        agent_card = await generate_agent_card(request, assistant_id)
        return JSONResponse(agent_card)

    except ValueError as e:
        # A2A validation error or assistant not found
        error_response = {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": str(e),
            },
        }
        return Response(
            content=meteorjson.dumps(error_response),
            status_code=400,
            media_type="application/json",
        )
    except Exception:
        logger.exception("Failed to generate agent card")
        error_response = {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }
        return Response(
            content=meteorjson.dumps(error_response),
            status_code=500,
            media_type="application/json",
        )


# ============================================================================
# Message Streaming
# ============================================================================


async def handle_message_stream(
    request: ApiRequest,
    params: dict[str, Any],
    assistant_id: str,
    rpc_id: str | int,
) -> Response:
    """Handle message/stream requests and stream JSON-RPC responses via SSE.

    Each SSE "data" is a JSON-RPC 2.0 response object. We emit:
    - An initial TaskStatusUpdateEvent with state "submitted".
    - Optionally a TaskStatusUpdateEvent with state "working" on first update.
    - A final Task result when the run completes.
    - A JSON-RPC error if anything fails.
    """
    client = _client()
    run_context = params.get("context")

    async def stream_body():
        try:
            message = params.get("message")
            if not message:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "Missing 'message' in params",
                        },
                    },
                )
                return

            message_id = message.get("messageId")
            if not message_id:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "Missing required 'messageId' in message",
                        },
                    },
                )
                return

            role = message.get("role")
            if not role:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "Missing required 'role' in message",
                        },
                    },
                )
                return

            parts = message.get("parts", [])
            if not parts:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "Message must contain at least one part",
                        },
                    },
                )
                return

            try:
                assistant = await _get_assistant(assistant_id, request.headers)
                await _validate_supports_messages(assistant, request.headers, parts)
            except ValueError as e:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": str(e),
                        },
                    },
                )
                return

            context_id_from_message = message.get("contextId")
            existing_task_id = message.get("taskId")
            if context_id_from_message is not None and not isinstance(
                context_id_from_message,
                str,
            ):
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "contextId must be a string",
                        },
                    },
                )
                return
            if existing_task_id is not None and not isinstance(existing_task_id, str):
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "taskId must be a string",
                        },
                    },
                )
                return

            is_new_task = existing_task_id is None
            if existing_task_id is None:
                context_id = context_id_from_message or str(uuid.uuid4())
                task_id = None
                task_start_id = str(uuid7())
                a2ui_mime_type = A2UI_MIME_TYPE
            else:
                task = await _resolve_task(
                    client,
                    task_id=existing_task_id,
                    context_id=context_id_from_message,
                    assistant_id=assistant_id,
                    headers=request.headers,
                )
                if task is None:
                    yield (
                        b"message",
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {
                                "code": ERROR_CODE_TASK_NOT_FOUND,
                                "message": f"Task not found: {existing_task_id}",
                            },
                        },
                    )
                    return
                if task.state in _TERMINAL_TASK_STATES:
                    yield (
                        b"message",
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {
                                "code": ERROR_CODE_UNSUPPORTED_OPERATION,
                                "message": "A terminal task cannot accept another message",
                            },
                        },
                    )
                    return
                context_id = task.context_id
                task_id = task.task_id
                task_start_id = None
                a2ui_mime_type = _a2ui_context_for_run(task.run).mime_type

            # Process A2A message parts into LangChain messages format
            try:
                a2ui = _a2ui_message_context(
                    params,
                    assistant,
                    request.headers,
                    default_mime_type=a2ui_mime_type,
                )
                message_role = _normalize_input_role(message.get("role", "ROLE_USER"))
                input_content = _process_a2a_message_parts(
                    parts,
                    message_role,
                    message_id,
                    a2ui=a2ui,
                    task_id=task_id,
                    task_start_id=task_start_id,
                )
            except A2UIValidationError as e:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": str(e),
                        },
                    },
                )
                return
            except ValueError as e:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_CONTENT_TYPE_NOT_SUPPORTED,
                            "message": str(e),
                        },
                    },
                )
                return

            # Extract and validate command (LangGraph extension for resuming interrupts)
            command, command_error = _extract_and_validate_command(
                message,
                context_id_from_message,
            )
            if command_error:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": command_error,
                    },
                )
                return
            if command is not None and command.get("resume") and existing_task_id is None:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {
                            "code": ERROR_CODE_INVALID_PARAMS,
                            "message": "taskId is required when resuming a task",
                        },
                    },
                )
                return
            if command is None:
                (
                    command,
                    command_error,
                    input_content,
                ) = await _maybe_promote_resume_to_command(
                    client=client,
                    parts=parts,
                    context_id=(context_id if existing_task_id else context_id_from_message),
                    task_id=existing_task_id,
                    input_content=input_content,
                    headers=request.headers,
                )
                if command_error:
                    yield (
                        b"message",
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": command_error,
                        },
                    )
                    return

            if existing_task_id is not None and command is None:
                await logger.awarning(
                    "User requested to resume a task without specifying a Command.",
                    task_id=existing_task_id,
                )

            stream = client.runs.stream(
                thread_id=context_id,
                assistant_id=assistant_id,
                stream_mode=["messages", "values"],
                if_not_exists="create",
                input=input_content,
                command=command,
                context=run_context,
                metadata=_a2a_run_metadata(
                    assistant,
                    a2ui,
                    task_id=task_id,
                    task_start_id=task_start_id,
                ),
                headers=request.headers,
            )

            # The first event is always metadata including the run_id
            run_event = await anext(stream)
            run_id = run_event.data.get("run_id")
            if not run_id:
                raise ValueError("Stream did not include run_id")
            run = await client.runs.get(
                thread_id=context_id,
                run_id=str(run_id),
                headers=request.headers,
            )
            context_id = str(run["thread_id"])
            if is_new_task:
                task_id = _make_task_id(context_id, str(run_id))

            # Emit initial Task object to establish task context
            initial_task = {
                "kind": "task",
                "id": task_id,
                "contextId": context_id,
                "history": [
                    {
                        "kind": "message",
                        **message,
                        "taskId": task_id,
                        "contextId": context_id,
                    },
                ],
                "status": {
                    "state": "TASK_STATE_SUBMITTED",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            }
            yield (
                b"message",
                {"jsonrpc": "2.0", "id": rpc_id, "result": {"task": initial_task}},
            )

            async def data_only_turn() -> list[Any] | None:
                if command is not None or "messages" in input_content:
                    return None
                run_messages = await _load_run_messages(
                    context_id,
                    str(run_id),
                    request.headers,
                )
                return run_messages.added

            result = None
            err = None
            notified_is_working = False
            async for chunk in stream:
                try:
                    if chunk.event == "metadata":
                        data = chunk.data or {}
                        if data.get("status") == "run_done":
                            is_interrupt = isinstance(result, dict) and "__interrupt__" in result
                            # Extract the final response parts (shared by both
                            # the completed and interrupt paths).
                            final_parts: list[dict[str, Any]] | None = None
                            if isinstance(result, dict):
                                turn = await data_only_turn()
                                try:
                                    final_parts = _extract_a2a_response(
                                        result,
                                        a2ui=a2ui,
                                        turn=turn,
                                    )
                                except A2UIValidationError:
                                    await logger.aexception(
                                        "Agent emitted an invalid A2UI payload",
                                    )
                                    yield (
                                        b"message",
                                        {
                                            "jsonrpc": "2.0",
                                            "id": rpc_id,
                                            "error": {
                                                "code": ERROR_CODE_INTERNAL_ERROR,
                                                "message": "Internal server error",
                                            },
                                        },
                                    )
                                    return
                                except InvalidAgentResponseError as e:
                                    yield (
                                        b"message",
                                        {
                                            "jsonrpc": "2.0",
                                            "id": rpc_id,
                                            "error": {
                                                "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                                                "message": str(e),
                                            },
                                        },
                                    )
                                    return
                                except Exception:
                                    await logger.aexception(
                                        "Failed to extract final message from result",
                                        result=result,
                                    )
                            if final_parts is None:
                                final_parts = [{"kind": "text", "text": str(result)}]

                            if is_interrupt:
                                # Interrupt path is unchanged: emit the interrupt
                                # artifact plus an INPUT_REQUIRED status carrying
                                # the agent's prompt as its message.
                                final_message = {
                                    "kind": "message",
                                    "role": "ROLE_AGENT",
                                    "parts": final_parts,
                                    "messageId": str(uuid.uuid4()),
                                    "taskId": task_id,
                                    "contextId": context_id,
                                }
                                yield (
                                    b"message",
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rpc_id,
                                        "result": {
                                            "taskId": task_id,
                                            "contextId": context_id,
                                            "kind": "artifact-update",
                                            "artifact": _create_interrupt_artifact(
                                                result["__interrupt__"],
                                            ),
                                        },
                                    },
                                )
                                yield (
                                    b"message",
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rpc_id,
                                        "result": {
                                            "taskId": task_id,
                                            "contextId": context_id,
                                            "kind": "status-update",
                                            "status": {
                                                "state": "TASK_STATE_INPUT_REQUIRED",
                                                "message": final_message,
                                                "timestamp": datetime.now(
                                                    UTC,
                                                ).isoformat(),
                                            },
                                            "final": True,
                                        },
                                    },
                                )
                                return

                            # Completed path: return the produced output as a
                            # first-class Artifact (A2A spec 3.7), emitted BEFORE
                            # the terminal status-update. The terminal event is
                            # output-free (state + timestamp only) so the answer
                            # is not duplicated into the status "message".
                            yield (
                                b"message",
                                {
                                    "jsonrpc": "2.0",
                                    "id": rpc_id,
                                    "result": _create_response_artifact_update(
                                        task_id=task_id,
                                        context_id=context_id,
                                        parts=final_parts,
                                        assistant_id=assistant_id,
                                    ),
                                },
                            )
                            yield (
                                b"message",
                                {
                                    "jsonrpc": "2.0",
                                    "id": rpc_id,
                                    "result": {
                                        "taskId": task_id,
                                        "contextId": context_id,
                                        "kind": "status-update",
                                        "status": {
                                            "state": "TASK_STATE_COMPLETED",
                                            "timestamp": datetime.now(UTC).isoformat(),
                                        },
                                        "final": True,
                                    },
                                },
                            )
                            return
                        # TODO: This should just be sent from the start as well
                        if data.get("run_id") and not notified_is_working:
                            notified_is_working = True
                            yield (
                                b"message",
                                {
                                    "jsonrpc": "2.0",
                                    "id": rpc_id,
                                    "result": {
                                        "taskId": task_id,
                                        "contextId": context_id,
                                        "kind": "status-update",
                                        "status": {"state": "TASK_STATE_WORKING"},
                                        "final": False,
                                    },
                                },
                            )
                    elif chunk.event == "error":
                        err = chunk.data
                    elif chunk.event == "values":
                        err = None  # Error was retriable
                        result = chunk.data
                    elif chunk.event.startswith("messages"):
                        err = None  # Error was retriable
                        items = chunk.data or []
                        if isinstance(items, list) and items:
                            update = _lc_items_to_status_update_event(
                                items,
                                task_id=task_id,
                                context_id=context_id,
                                state="TASK_STATE_WORKING",
                                v1=getattr(
                                    getattr(request, "state", None),
                                    "a2a_v1_format",
                                    False,
                                ),
                            )
                            # Skip emitting events with no meaningful content
                            # (e.g. Anthropic metadata-only chunks).
                            msg = update.get("status", {}).get("message", {})
                            parts = msg.get("parts", [])
                            has_content = any((p.get("text") or p.get("data")) for p in parts)
                            if has_content:
                                yield (
                                    b"message",
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rpc_id,
                                        "result": update,
                                    },
                                )
                    elif chunk.event != "end":
                        await logger.awarning(
                            "Ignoring unknown event type: " + chunk.event,
                        )

                except Exception as e:
                    await logger.aexception("Failed to process message stream")
                    err = {"error": type(e).__name__, "message": str(e)}
                    continue

            # The stream ended: report the final state from the last error or result.
            canceled = _is_cancel_error(err)
            final_message = None
            if not canceled and isinstance(err, dict) and ("__error__" in err or "error" in err):
                msg = (
                    err.get("__error__", {}).get("error")
                    if isinstance(err.get("__error__"), dict)
                    else err.get("message")
                )
                await logger.aerror("Failed to process message stream", err=err)
                final_message = {
                    "kind": "message",
                    "role": "ROLE_AGENT",
                    "parts": [{"kind": "text", "text": str(msg or "")}],
                    "messageId": str(uuid.uuid4()),
                    "taskId": task_id,
                    "contextId": context_id,
                }
            # Determine final state: canceled > failed > input-required > completed
            if canceled:
                fallback_state = "TASK_STATE_CANCELED"
            elif err:
                fallback_state = "TASK_STATE_FAILED"
            elif isinstance(result, dict) and "__interrupt__" in result:
                fallback_state = "TASK_STATE_INPUT_REQUIRED"
            else:
                fallback_state = "TASK_STATE_COMPLETED"
            fallback = {
                "taskId": task_id,
                "contextId": context_id,
                "kind": "status-update",
                "status": {
                    "state": fallback_state,
                    **({"message": final_message} if final_message else {}),
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                "final": True,
            }
            # Emit the produced output as an artifact before the terminal event
            # (mirrors the run_done path). Only when the run completed normally
            # and we actually captured a result; a degenerate empty exit keeps
            # its plain terminal status-update.
            if fallback_state == "TASK_STATE_COMPLETED" and isinstance(result, dict):
                turn = await data_only_turn()
                try:
                    fallback_parts = _extract_a2a_response(result, a2ui=a2ui, turn=turn)
                except A2UIValidationError:
                    await logger.aexception("Agent emitted an invalid A2UI payload")
                    yield (
                        b"message",
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {
                                "code": ERROR_CODE_INTERNAL_ERROR,
                                "message": "Internal server error",
                            },
                        },
                    )
                    return
                except InvalidAgentResponseError as e:
                    yield (
                        b"message",
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "error": {
                                "code": ERROR_CODE_INVALID_AGENT_RESPONSE,
                                "message": str(e),
                            },
                        },
                    )
                    return
                except Exception:
                    await logger.aexception(
                        "Failed to extract final message from result",
                        result=result,
                    )
                    fallback_parts = [{"kind": "text", "text": str(result)}]
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": _create_response_artifact_update(
                            task_id=task_id,
                            context_id=context_id,
                            parts=fallback_parts,
                            assistant_id=assistant_id,
                        ),
                    },
                )
            # Emit interrupt artifact as separate event
            if isinstance(result, dict) and "__interrupt__" in result:
                yield (
                    b"message",
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "taskId": task_id,
                            "contextId": context_id,
                            "kind": "artifact-update",
                            "artifact": _create_interrupt_artifact(
                                result["__interrupt__"],
                            ),
                        },
                    },
                )
            yield (b"message", {"jsonrpc": "2.0", "id": rpc_id, "result": fallback})
        except Exception as e:
            await logger.aerror(
                f"Error in message/stream for assistant {assistant_id}: {e!s}",
                exc_info=True,
            )
            yield (
                b"message",
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {
                        "code": ERROR_CODE_INTERNAL_ERROR,
                        "message": "Internal server error",
                    },
                },
            )

    spec_format = getattr(request.state, "a2a_spec_format", False)
    v1_format = getattr(request.state, "a2a_v1_format", False)

    async def consume_():
        async for event_type, data in stream_body():
            if v1_format:
                data = to_v1_response(data)
            elif spec_format:
                data = _to_spec_format(data)
            chunk = (event_type, _serialize_a2a_sse_payload(data))
            await logger.adebug("A2A.stream_body: Yielding chunk", chunk=chunk)
            yield chunk

    return EventSourceResponse(
        consume_(),
        headers={"Content-Type": "text/event-stream"},
    )


# ============================================================================
# Route Definitions
# ============================================================================


async def handle_a2a_assistant_endpoint(request: ApiRequest) -> Response:
    """A2A endpoint handler for specific assistant.
    ---
    summary: A2A endpoint handler for specific assistant.
    description: >
        Handles A2A JSON-RPC requests for a specific assistant identified
        by the assistant_id path parameter.
        Expected URL is /a2a/{assistant_id}
    """
    # Extract assistant_id from URL path params
    assistant_id = request.path_params.get("assistant_id")
    if not assistant_id:
        return create_error_response("Missing assistant ID in URL", 400)

    if request.method == "POST":
        return await handle_post_request(request, assistant_id)
    elif request.method == "GET":
        # Return agent card for this assistant (A2A spec: GET on agent URL returns card)
        return await handle_assistant_agent_card_endpoint(request)
    elif request.method == "DELETE":
        return handle_delete_request()
    else:
        return Response(status_code=405)  # Method Not Allowed


async def handle_assistant_agent_card_endpoint(request: ApiRequest) -> Response:
    """Serve Agent Card for a specific assistant via path parameter.
    ---
    summary: Serve Agent Card for a specific assistant via path parameter.
    description: >
        Serves the Agent Card for a specific assistant via path parameter,
        following the A2A multi-tenant pattern where each agent has its own
        well-known agent card path.
        Expected URL is /a2a/{assistant_id}/.well-known/agent-card.json
    """
    try:
        assistant_id = request.path_params.get("assistant_id")
        if not assistant_id:
            error_response = {
                "error": {
                    "code": ERROR_CODE_INVALID_PARAMS,
                    "message": "Missing assistant_id in path",
                },
            }
            return Response(
                content=meteorjson.dumps(error_response),
                status_code=400,
                media_type="application/json",
            )

        agent_card = await generate_agent_card(request, assistant_id)
        return JSONResponse(agent_card)

    except ValueError as e:
        error_response = {
            "error": {
                "code": ERROR_CODE_INVALID_PARAMS,
                "message": str(e),
            },
        }
        return Response(
            content=meteorjson.dumps(error_response),
            status_code=400,
            media_type="application/json",
        )
    except Exception:
        logger.exception("Failed to generate agent card")
        error_response = {
            "error": {
                "code": ERROR_CODE_INTERNAL_ERROR,
                "message": "Internal server error",
            },
        }
        return Response(
            content=meteorjson.dumps(error_response),
            status_code=500,
            media_type="application/json",
        )


a2a_routes = [
    # Per-assistant A2A endpoints: /a2a/{assistant_id}
    ApiRoute(
        "/a2a/{assistant_id}",
        handle_a2a_assistant_endpoint,
        methods=["GET", "POST", "DELETE"],
    ),
    ApiRoute(
        "/a2a/{assistant_id}/",
        handle_a2a_assistant_endpoint,
        methods=["GET", "POST", "DELETE"],
        include_in_schema=False,
    ),
    # Per-assistant agent card (multi-tenant pattern)
    ApiRoute(
        "/a2a/{assistant_id}/.well-known/agent-card.json",
        handle_assistant_agent_card_endpoint,
        methods=["GET"],
    ),
    ApiRoute(
        "/a2a/{assistant_id}/.well-known/agent.json",
        handle_assistant_agent_card_endpoint,
        methods=["GET"],
    ),
    # Domain-root agent card (with query param or env var fallback)
    ApiRoute(
        "/.well-known/agent-card.json",
        handle_agent_card_endpoint,
        methods=["GET"],
    ),
]
