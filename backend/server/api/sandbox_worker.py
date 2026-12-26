"""Runs the attempts core-api hands to this sandbox.

To hand over an attempt, core-api writes a JSON file to ``<dir>/inbox/<id>.json``
with run_id, thread_id, attempt, drains, and dispatched_at_ms. It writes to a
temporary name and renames it, so this module never reads a half-written file.

A thread runs one attempt at a time. If a new attempt arrives while one is
running, core-api has given up on the running one, so it is cancelled.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import random
import time
from typing import TYPE_CHECKING, Any
from uuid import UUID

import meteorjson
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

logger = logging.getLogger("server.api.sandbox_worker")

POLL_INTERVAL_SECS = 0.05
CANCEL_GRACE_SECS = 10.0
RESUME_GAP_SECS = 5.0
METADATA_URL = "http://169.254.169.254"
ACTIVITY_INTERVAL_SECS = 10.0
ACTIVITY_MIN_INTERVAL_SECS = 1.0
ACTIVITY_TIMEOUT_SECS = 2.0

Assignment = dict[str, Any]


def take_latest(inbox: Path) -> Assignment | None:
    """Return the newest attempt in the inbox, or None, and empty the inbox.

    Older attempts are discarded: core-api has given up on them.
    """
    paths = sorted(inbox.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
    if not paths:
        return None
    for stale in paths[:-1]:
        logger.warning("Dropping superseded assignment %s", stale.name)
        with contextlib.suppress(FileNotFoundError):
            stale.unlink()
    newest = paths[-1]
    try:
        return json.loads(newest.read_text())
    except OSError, ValueError:
        logger.exception("Dropping unreadable assignment %s", newest.name)
        return None
    finally:
        with contextlib.suppress(FileNotFoundError):
            newest.unlink()


async def _cancel(task: asyncio.Task[Any] | None) -> None:
    """Cancel the task and wait up to CANCEL_GRACE_SECS for it to stop."""
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.wait({task}, timeout=CANCEL_GRACE_SECS)


async def _cancel_until_stopped(task: asyncio.Task[Any]) -> None:
    """Cancel the task and wait until it stops, however long that takes.

    Graph code can catch the cancellation and keep going, and two attempts on
    one thread must never run at once.
    """
    while not task.done():
        task.cancel()
        if not (await asyncio.wait({task}, timeout=CANCEL_GRACE_SECS))[0]:
            logger.warning(
                "A cancelled attempt is still running; the next attempt waits for it",
            )


async def serve(
    inbox: Path,
    run: Callable[[Assignment], Awaitable[None]],
    *,
    poll_interval: float = POLL_INTERVAL_SECS,
    resumed: Callable[[float], Awaitable[None]] | None = None,
    resume_gap: float = RESUME_GAP_SECS,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    stop: asyncio.Event | None = None,
    started: asyncio.Event | None = None,
) -> None:
    """Check the inbox every poll_interval and run what arrives, one attempt at a time.

    A new attempt cancels the one running, and starts once that one has stopped.

    This loop also notices when the sandbox was paused and resumed. The
    monotonic clock stops while the sandbox is paused, but the wall clock is
    set forward on resume, so a gap between them is time spent paused. When it
    exceeds resume_gap, resumed is called with the paused seconds before
    anything else runs. A blocked event loop or a slow cancellation moves both
    clocks, so neither looks like a resume.
    """
    current: asyncio.Task[None] | None = None
    last_wall, last_mono = clock(), monotonic()
    # Set only now, so a snapshot taken after it still sees the pause.
    if started is not None:
        started.set()
    try:
        while stop is None or not stop.is_set():
            wall, mono = clock(), monotonic()
            paused = (wall - last_wall) - (mono - last_mono)
            last_wall, last_mono = wall, mono
            if resumed is not None and paused > resume_gap:
                await resumed(paused)
            if (assignment := take_latest(inbox)) is not None:
                if current is not None and not current.done():
                    logger.warning(
                        "Cancelling the running attempt: run %s attempt %s replaces it",
                        assignment.get("run_id"),
                        assignment.get("attempt"),
                    )
                    await _cancel_until_stopped(current)
                    assignment = take_latest(inbox) or assignment
                current = asyncio.create_task(run(assignment))
            await asyncio.sleep(poll_interval)
    finally:
        await _cancel(current)


async def _reseed_random() -> None:
    # Otherwise every sandbox resumed from the same snapshot generates the
    # same random numbers.
    random.seed()


async def _reconnect_core_api() -> None:
    from server.api.grpc.client import reset_shared_clients  # noqa: PLC0415

    reset_shared_clients()


async def _reconnect_store() -> None:
    from server.api.runtime import store  # noqa: PLC0415

    await store.reconnect_after_resume()


async def reconnect_after_resume(paused_secs: float) -> None:
    """Reconnect to core-api after the sandbox resumes from a memory snapshot.

    The process still holds its old connections, but they no longer work. It
    reaches Postgres and Redis only through core-api, so the core-api client
    and the store are the only connections to replace. Each step runs even if
    an earlier one fails.
    """
    logger.info("Resumed after %.0f s paused, as from a memory snapshot", paused_secs)
    for step in (_reseed_random, _reconnect_core_api, _reconnect_store):
        try:
            await step()
        except Exception:
            logger.exception("Reconnecting after a resume failed at %s", step.__name__)


async def report_activity() -> float:
    """Tell the sandbox host this sandbox is busy, and return its idle timeout in seconds (0 if it has none)."""
    import httpx  # noqa: PLC0415

    # Use a new connection each time. After a resume or a move to another
    # host, a kept connection would reach the wrong host.
    async with httpx.AsyncClient(
        trust_env=False,
        timeout=ACTIVITY_TIMEOUT_SECS,
    ) as client:
        response = await client.post(f"{METADATA_URL}/v1/activity")
        response.raise_for_status()
        return float(response.json().get("idle_ttl_seconds") or 0)


async def keep_awake(*, interval: float = ACTIVITY_INTERVAL_SECS) -> None:
    """Report that the sandbox is busy until cancelled.

    Reports go out every interval seconds, or every third of the idle timeout
    if that is shorter. Without them, the host would stop the sandbox as idle
    mid-run: the handoff command has already exited, and nothing else shows
    the host that the sandbox is working.
    """
    warned = False
    while True:
        wait = interval
        try:
            if (ttl := await report_activity()) > 0:
                wait = min(interval, max(ttl / 3, ACTIVITY_MIN_INTERVAL_SECS))
        except Exception:
            # Warn on the first failure only; later ones are logged at debug level.
            logger.log(
                logging.DEBUG if warned else logging.WARNING,
                "Reporting activity to the sandbox host failed; the sandbox may be stopped as idle",
                exc_info=True,
            )
            warned = True
        await asyncio.sleep(wait)


def _encryption_context(encoded: dict[str, str] | None) -> dict[str, Any] | None:
    """Decode the handoff's encryption context.

    Each value is base64, and normally JSON, as in encryption_context_from_proto.
    """
    if not encoded:
        return None
    context: dict[str, Any] = {}
    for key, value in encoded.items():
        raw = base64.b64decode(value)
        try:
            context[key] = meteorjson.loads(raw)
        except meteorjson.JSONDecodeError:
            context[key] = raw
    return context


@retry(
    retry=retry_if_not_exception_type(StopAsyncIteration),
    wait=wait_exponential(multiplier=0.25, exp_base=4),
    stop=stop_after_attempt(4),
    before_sleep=before_sleep_log(logger, logging.WARNING, exc_info=True),
    reraise=True,
)
async def fetch_run(run_id: UUID, thread_id: UUID) -> Any:
    """Fetch the attempt's run from core-api, retrying if core-api can't be reached.

    If this fetch failed, core-api would not find out until the run's claim
    expired, so it is worth a few retries.
    """
    from server.api.grpc.ops import Runs  # noqa: PLC0415

    return await anext(await Runs.get(None, run_id, thread_id=thread_id))


async def run_assignment(assignment: Assignment) -> None:
    from server.api.webhook import call_webhook  # noqa: PLC0415
    from server.api.worker import worker  # noqa: PLC0415

    run_id = UUID(assignment["run_id"])
    thread_id = UUID(assignment["thread_id"])
    attempt = int(assignment["attempt"])
    dispatched_at_ms = assignment.get("dispatched_at_ms")
    if dispatched_at_ms is not None:
        logger.info(
            "Picked up run %s attempt %d %d ms after core-api handed it over",
            run_id,
            attempt,
            int(time.time() * 1000) - int(dispatched_at_ms),
        )
    started = time.monotonic()
    reporting = asyncio.create_task(keep_awake())
    try:
        run = await fetch_run(run_id, thread_id)
        result = await worker(
            run,
            attempt,
            asyncio.get_running_loop(),
            encryption_context=_encryption_context(
                assignment.get("encryption_context"),
            ),
            drains=int(assignment.get("drains", 0)),
        )
        logger.info(
            "Run %s attempt %d finished in %.0f ms",
            run_id,
            attempt,
            (time.monotonic() - started) * 1000,
        )
        # Like the queue, call the webhook after the run's final status is saved,
        # and don't fail the attempt if the webhook fails.
        if result and result["webhook"]:
            await call_webhook(result)
    except asyncio.CancelledError:
        logger.warning("Run %s attempt %d was cancelled", run_id, attempt)
        raise
    except Exception:
        logger.exception("Run %s attempt %d failed", run_id, attempt)
    finally:
        await _cancel(reporting)
