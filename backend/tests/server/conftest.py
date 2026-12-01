"""Fixtures for the agent-server tests."""

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

BACKEND = Path(__file__).resolve().parents[2]


class Abort(Exception):  # noqa: N818 - mirrors grpc's abort, which is not an "Error" by name
    """Raised by `FakeContext.abort`, the way grpc.aio aborts unwind a handler."""

    def __init__(self, code: object, details: str) -> None:
        """Record the status code and details the handler aborted with."""
        super().__init__(details)
        self.code = code
        self.details = details


class FakeContext:
    """Minimal stand-in for `grpc.aio.ServicerContext`."""

    async def abort(self, code: object, details: str = "") -> None:
        """Abort the RPC."""
        raise Abort(code, details)


@pytest.fixture
def grpc_context() -> FakeContext:
    """Return a servicer context whose `abort` raises `Abort`."""
    return FakeContext()


@pytest.fixture
def run_server_python() -> Callable[..., subprocess.CompletedProcess[str]]:
    """Run a snippet in a fresh interpreter with the server packages importable.

    The server reads its configuration at import time, so anything that
    depends on environment variables needs its own process.
    """

    def run(code: str, **env: str) -> subprocess.CompletedProcess[str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith(("LANGGRAPH_", "REQUIRE_"))}
        base["PYTHONPATH"] = os.pathsep.join([str(BACKEND.parent), str(BACKEND)])
        base["LANGGRAPH_RUNTIME_EDITION"] = "postgres"
        base.update(env)
        return subprocess.run(  # noqa: S603 - fixed interpreter, test-authored snippet
            [sys.executable, "-c", code],
            cwd=BACKEND,
            env=base,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    return run
