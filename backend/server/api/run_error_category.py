"""Classify terminal run failures for the `error_category` metric tag.

Values match the Go core's `ErrorCategory` names so both runtimes share monitors.
"""

import sysconfig
from types import TracebackType

from langgraph.errors import GraphRecursionError
from starlette.exceptions import HTTPException

from server.api.errors import UserTimeout
from server.api.js.errors import RemoteException

# Frames in these packages run platform persistence (checkpointer, store, queue)
# or the API itself. Checkpointers customers bring (`langgraph.checkpoint.redis`
# and the like) run on their infrastructure, so they don't count.
_INTERNAL_MODULE_PREFIXES = (
    "server.runtime",
    "server.grpc_common",
    "server.api",
)
# Pregel calls graph nodes from `_retry`, so an error that reaches that module
# before any platform frame came from a node, even if every deeper frame is a
# library. Errors Pregel raises itself come from the graph's shape (conflicting
# writes, bad sends) and the customer's pinned langgraph, not the platform.
_GRAPH_RUNNER_MODULE_PREFIX = "langgraph.pregel"
_NODE_CALL_MODULE = "langgraph.pregel._retry"
# Writing a checkpoint fails on unserializable values that graph code put in
# state; reading one back fails on stored data, which stays internal.
_SERDE_MODULE_PREFIXES = ("langgraph.checkpoint.serde", "server.api.serde")
_SERDE_WRITE_FUNCTIONS = frozenset({"dumps_typed", "_msgpack_default"})
_LIBRARY_PATH_PREFIXES = tuple(
    {
        sysconfig.get_paths()["stdlib"],
        sysconfig.get_paths()["platstdlib"],
    },
)


def _is_library_frame(filename: str) -> bool:
    return (
        "site-packages" in filename
        or "dist-packages" in filename
        or filename.startswith("<")
        or filename.startswith(_LIBRARY_PATH_PREFIXES)
    )


def _frames_innermost_first(
    tb: TracebackType | None,
) -> list[tuple[str, str, str]]:
    frames = []
    while tb is not None:
        frame = tb.tb_frame
        code = frame.f_code
        frames.append(
            (frame.f_globals.get("__name__", ""), code.co_filename, code.co_name),
        )
        tb = tb.tb_next
    return frames[::-1]


def run_error_category(exception: BaseException) -> str:
    if isinstance(exception, TimeoutError | UserTimeout):
        return "timeout"
    if isinstance(exception, GraphRecursionError):
        return "recursion_limit"
    # 4xx raised while loading the graph, e.g. a factory that returns no graph.
    if isinstance(exception, HTTPException) and exception.status_code < 500:
        return "user_code_execution"
    if isinstance(exception, RemoteException):
        return "user_code_execution"
    for module, filename, function in _frames_innermost_first(exception.__traceback__):
        if module.startswith(_SERDE_MODULE_PREFIXES):
            if function in _SERDE_WRITE_FUNCTIONS:
                return "user_code_execution"
            continue
        if module.startswith(_INTERNAL_MODULE_PREFIXES):
            return "internal"
        if module.startswith(_GRAPH_RUNNER_MODULE_PREFIX):
            if module == _NODE_CALL_MODULE:
                return "user_code_execution"
            return "user_graph_error"
        if not _is_library_frame(filename):
            return "user_code_execution"
    return "user_code_execution"
