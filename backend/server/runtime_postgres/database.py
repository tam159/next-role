"""No Python-side connections: every read and write goes through the core over gRPC."""

from collections.abc import Awaitable, Callable

from server.api.runtime.database import (
    CoreApiConnectionProto,
    connect,
    healthcheck,
    pool_stats,
    start_pool,
    stop_pool,
)

__all__ = [
    "CoreApiConnectionProto",
    "connect",
    "dependency_checks",
    "healthcheck",
    "pool_stats",
    "start_pool",
    "stop_pool",
]


def dependency_checks() -> dict[str, Callable[[], Awaitable[None]]]:
    """Health probes for the data dependencies this process owns: none.

    `/ok` adds one entry per probe next to its own `core_api` check.
    """
    return {}
