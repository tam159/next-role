"""The process that runs in an app's sandboxes: python -m server.api.sandbox_entrypoint

It does two jobs. It serves the API on ``PORT`` (default 8000), and it runs the
attempts core-api hands it through an inbox (see ``sandbox_worker``). In the
app's sandbox function only the API is used. In a thread's sandbox only the
inbox is used.

Because the process is the same in both, one memory snapshot of it, taken once
it is ready, can start either kind of sandbox already warm.

It keeps these files in ``LANGGRAPH_EXECUTOR_DIR`` (default
``/tmp/langgraph-executor``):

- ``daemon.lock``: locked while the process runs, so a sandbox runs only one.
- ``daemon.pid``: the process ID.
- ``daemon.addr``: the core-api address the process connects to.
- ``ready``: written once the API is up and the inbox is being checked.
- ``inbox/<id>.json``: attempts from core-api.

The handoff command reads ``daemon.pid`` and ``daemon.addr`` to decide whether
to start the process, or to restart it because it connects to a different
core-api.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import sys
import time
from pathlib import Path

from server.api import sandbox_server, sandbox_worker

PROCESS_STARTED = time.monotonic()

logger = logging.getLogger("server.api.sandbox_entrypoint")

EXECUTOR_DIR = Path(os.environ.get("LANGGRAPH_EXECUTOR_DIR", "/tmp/langgraph-executor"))


def take_lock(directory: Path) -> int | None:
    """Lock the directory for this process.

    Return the lock's file descriptor, or None if another process holds it.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / "daemon.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    (directory / "daemon.pid").write_text(str(os.getpid()))
    return fd


async def amain() -> int:
    from server.api import config  # noqa: PLC0415

    sandbox_server.configure_logging()
    if take_lock(EXECUTOR_DIR) is None:
        logger.info("Another entrypoint process already runs in this sandbox")
        return 0
    ready = EXECUTOR_DIR / "ready"
    ready.unlink(missing_ok=True)
    # The handoff restarts this process if core-api's address has changed.
    (EXECUTOR_DIR / "daemon.addr").write_text(config.LSD_GRPC_SERVER_ADDRESS or "")

    serving = await sandbox_server.start_api_server()
    if serving is None:
        return 1

    inbox = EXECUTOR_DIR / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    stop, started = asyncio.Event(), asyncio.Event()
    worker = asyncio.create_task(
        sandbox_worker.serve(
            inbox,
            sandbox_worker.run_assignment,
            resumed=sandbox_worker.reconnect_after_resume,
            stop=stop,
            started=started,
        ),
    )
    # A memory snapshot may be taken as soon as ready appears, and the worker
    # must already be timing the gap that marks a resume.
    await started.wait()
    ready.write_text(str(os.getpid()))
    logger.info("Ready in %.0f ms", (time.monotonic() - PROCESS_STARTED) * 1000)
    try:
        await serving
    finally:
        stop.set()
        await worker
    return 0


def main() -> None:
    # The process runs only the attempts handed to it, so the API server must
    # not claim runs with its own queue. Set before server.api.config loads.
    os.environ["N_JOBS_PER_WORKER"] = "0"
    # Start a new session so this process keeps running after the handoff command exits.
    with contextlib.suppress(OSError):
        os.setsid()
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
