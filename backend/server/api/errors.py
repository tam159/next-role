from typing import Any

import jsonschema_rs
import structlog
from langgraph import errors as langgraph_errors
from langgraph.errors import EmptyInputError, InvalidUpdateError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from server.api.js.errors import RemoteException
from server.api.runtime.retry import OVERLOADED_EXCEPTIONS

logger = structlog.stdlib.get_logger(__name__)

UNKNOWN_INTERRUPT_ERROR = "UnknownInterruptError"


def unknown_interrupt_error(exc: BaseException) -> dict[str, Any] | None:
    """The error payload when strict resume refused an answer, else None.

    Its message and ids describe the answer the client sent, so they reach
    the client in full. A JS graph's error arrives as a RemoteException, which
    carries only the class name.
    """
    if isinstance(exc, RemoteException):
        return exc.dict() if exc.error == UNKNOWN_INTERRUPT_ERROR else None
    # Absent before langgraph 1.2.20, which has no strict resume to raise it.
    error_class = getattr(langgraph_errors, UNKNOWN_INTERRUPT_ERROR, None)
    if error_class is None or not isinstance(exc, error_class):
        return None
    return {
        "error": UNKNOWN_INTERRUPT_ERROR,
        "message": str(exc),
        "reason": getattr(exc, "reason", None),
        "interrupt_ids": list(getattr(exc, "interrupt_ids", ())),
        "pending_ids": list(getattr(exc, "pending_ids", ())),
    }


def is_body_allowed_for_status_code(status_code: int | None) -> bool:
    if status_code is None:
        return True
    return not (status_code < 200 or status_code in {204, 205, 304})


async def http_exception_handler(request: Request, exc: HTTPException) -> Response:
    headers = getattr(exc, "headers", None)
    if not is_body_allowed_for_status_code(exc.status_code):
        return Response(status_code=exc.status_code, headers=headers)

    detail = exc.detail
    if not detail or not isinstance(detail, str):
        logger.warning(
            "HTTPException detail is not a string or was not set",
            detail_type=type(detail).__name__,
            status_code=exc.status_code,
        )
        # Use safe fallback that won't fail or leak sensitive info
        detail = "unknown error"

    return JSONResponse(
        {"detail": detail},
        status_code=exc.status_code,
        headers=headers,
    )


async def validation_error_handler(request, exc: jsonschema_rs.ValidationError):
    request.scope["error_detail"] = str(exc)
    return await http_exception_handler(
        request,
        HTTPException(status_code=422, detail=str(exc)),
    )


async def value_error_handler(request, exc: ValueError):
    logger.exception("Bad Request Error", exc_info=exc)
    return await http_exception_handler(
        request,
        HTTPException(status_code=400, detail=str(exc)),
    )


async def remote_exception_handler(request, exc: RemoteException):
    logger.exception("Remote Exception", exc_info=exc)
    return await http_exception_handler(
        request,
        HTTPException(status_code=500, detail=str(exc)),
    )


async def overloaded_error_handler(request, exc: ValueError):
    logger.exception("Overloaded Error", exc_info=exc)
    return await http_exception_handler(
        request,
        HTTPException(status_code=503, detail="Service Unavailable"),
    )


def app_exception_handlers() -> dict:
    """The exception handlers shared by the server app and the operator routes."""

    return {
        HTTPException: http_exception_handler,
        ValueError: value_error_handler,
        InvalidUpdateError: value_error_handler,
        EmptyInputError: value_error_handler,
        jsonschema_rs.ValidationError: validation_error_handler,
        RemoteException: remote_exception_handler,
    } | {exc: overloaded_error_handler for exc in OVERLOADED_EXCEPTIONS}


class DispatchDisconnectedError(Exception):
    """The executor lost its Dispatch RPC before the run finished."""

    def __init__(self):
        super().__init__(
            "Execution connection to the orchestrator was lost. The run may be retried.",
        )


class UserInterrupt(Exception):
    def __init__(self, message="User interrupted the run"):
        super().__init__(message)


class UserRollback(UserInterrupt):
    def __init__(self, message="User requested rollback of the run"):
        super().__init__(message)


class UserTimeout(Exception):
    def __init__(self, timeout_error: TimeoutError):
        super().__init__(timeout_error)
        self.timeout_error = timeout_error


class AgentDisabledError(RuntimeError):
    """Agent Auth reports the deployment's agent disabled, so the run fails before it starts."""

    def __init__(self, message="Agent is disabled, so it can't start new runs."):
        super().__init__(message)


class StreamCutError(Exception):
    """The event stream behind a response ended before its run did.

    The SSE response aborts instead of sending an ``error`` event, so the SDKs
    reconnect run and thread streams with ``Last-Event-ID``. Behind a custom
    ``BaseHTTPMiddleware``, which would end an aborted response cleanly, the
    response sends an ``error`` event instead.
    """
