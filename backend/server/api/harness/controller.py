"""Runs a harness thread's runs through its agent program.

Each thread has one ``ThreadController``. It starts the thread's program
(an activation) when a run arrives, gives it the run as an inbox item, applies
the program's events to the thread's values and stream, and ends the run when
the program reports the outcome. The program stays up between runs, and is
asked to park once the thread has been idle for a while.

The thread's values live on its core-api row, not in checkpoints. The program
keeps each event that changes them until it hears they are stored
(``events.ack``), so the controller acks only after committing the values the
events made, and an event applied twice is harmless.

Runs reach a thread one at a time, through the queue, so a message never
arrives while a turn runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from server.api import config
from server.api.grpc.ops import Runs, Threads
from server.api.harness.inputs import (
    InvalidRunInput,
    decision_items,
    input_messages,
    message_item,
)
from server.api.harness.program import EXIT_LOCKED, Program
from server.api.harness.projection import Out, Projection, interrupt_from_pending
from server.api.serde import json_dumpb
from server.api.utils.uuids import uuid7

if TYPE_CHECKING:
    from server.api.schema import Run

logger = structlog.stdlib.get_logger(__name__)

IDLE_PARK_SECS = 30.0
CANCEL_GRACE_SECS = 10.0
HELLO_TIMEOUT_SECS = 300.0
COMMIT_INTERVAL_SECS = 1.0
LOCKED_RETRY_SECS = 2.0
LOCKED_RETRIES = 3
PARK_WAIT_SECS = 30.0


class ProgramStartFailed(Exception):
    """The program exited, or never said hello, before it could take the run."""


class ProgramLost(Exception):
    """The program exited without finishing the run's turn."""


class ProgramError(Exception):
    """The program ended the run's turn with an error."""


class MessageFailed(Exception):
    """The program couldn't take the run's message."""


class StaleDecision(Exception):
    """Nothing was pending under any interrupt the run answered."""


@dataclass(slots=True)
class _Run:
    run_id: str
    stream_modes: set[str]
    # A decision run's items, by inbox seq: the interrupt each answers.
    decisions: dict[int, str] = field(default_factory=dict)
    acks: dict[int, str] = field(default_factory=dict)
    turn_id: str | None = None
    stopping: str | None = None
    outcome: asyncio.Future[tuple[str, BaseException | None]] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future(),
    )

    def finish(self, status: str, exception: BaseException | None = None) -> None:
        if not self.outcome.done():
            self.outcome.set_result((status, exception))


_controllers: dict[str, ThreadController] = {}


def get_controller(thread_id: str) -> ThreadController:
    if (ctl := _controllers.get(thread_id)) is None:
        ctl = _controllers[thread_id] = ThreadController(thread_id)
    return ctl


class ThreadController:
    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        # Seeded from the thread's row as each run starts.
        self.projection = Projection(thread_id)
        self.program: Program | None = None
        self.run: _Run | None = None
        self.applied_oseq = 0
        self.dirty = False
        self.next_seq = 1
        self._hello: asyncio.Future[dict[str, Any]] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._park: asyncio.Task[None] | None = None
        # Event application, and the snapshot a commit takes, never interleave.
        self._apply_lock = asyncio.Lock()
        # Commits land in order.
        self._commit_lock = asyncio.Lock()
        self._run_lock = asyncio.Lock()
        self._publisher_id = uuid7().hex
        self._seqs = itertools.count()

    async def execute(self, run: Run, attempt: int) -> dict[str, Any]:
        """Run one run through the program; return what the worker would return."""
        async with self._run_lock:
            started_at = datetime.now(UTC).isoformat()
            run_id, thread_id = str(run["run_id"]), str(run["thread_id"])
            kwargs = run["kwargs"]
            async with Runs.enter(run["run_id"], run["thread_id"], None, True) as done:
                status, exception = await self._execute(run, attempt, done)
                if exception is not None:
                    await self._publish_one(run_id, "error", exception)
                await self._commit(
                    run_id=run_id,
                    status=status,
                    exception=exception,
                    graph_id=kwargs["config"]["configurable"]["graph_id"],
                )
            logger.info(
                "Harness run finished",
                run_id=run_id,
                thread_id=thread_id,
                status=status,
                attempt=attempt,
            )
            return {
                "checkpoint": self.projection.checkpoint(),
                "status": status,
                "exception": exception if isinstance(exception, Exception) else None,
                "run": run,
                "webhook": kwargs.get("webhook"),
                "run_started_at": started_at,
                "run_ended_at": datetime.now(UTC).isoformat(),
            }

    async def _execute(
        self,
        run: Run,
        attempt: int,
        done: Any,
    ) -> tuple[str, BaseException | None]:
        run_id = str(run["run_id"])
        kwargs = run["kwargs"]
        modes = kwargs.get("stream_mode") or ["values"]
        r = _Run(run_id, {modes} if isinstance(modes, str) else set(modes))
        if self._park is not None:
            self._park.cancel()
        await self._publish_one(
            run_id,
            "metadata",
            {"run_id": run_id, "attempt": attempt},
        )
        try:
            await self._seed()
            program = await self._ensure_program(run)
        except ProgramStartFailed as e:
            return "error", e
        configurable = kwargs["config"]["configurable"]
        user_id = configurable.get("langgraph_auth_user_id")
        messages: list[dict[str, Any]] = []
        try:
            command = kwargs.get("command") or {}
            if "resume" in command:
                items = decision_items(
                    run_id,
                    command["resume"],
                    self.projection.interrupts,
                    user_id,
                )
            else:
                messages = input_messages(run_id, kwargs.get("input"))
                items = [
                    message_item(run_id, messages, run.get("metadata") or None, user_id),
                ]
        except InvalidRunInput as e:
            return "error", e

        self.run = r
        try:
            async with self._apply_lock:
                self.projection.run_id = run_id
                if messages:
                    await self._publish_outs(
                        run_id,
                        self.projection.add_input(messages),
                    )
                    self.dirty = True
                for item in items:
                    item["seq"] = self.next_seq
                    self.next_seq += 1
                    if item["type"] == "decision":
                        r.decisions[item["seq"]] = item["interrupt_id"]
            for item in items:
                await program.send(item)
            return await self._await_outcome(r, done)
        finally:
            self.run = None
            self._schedule_park()

    async def _await_outcome(
        self,
        r: _Run,
        done: Any,
    ) -> tuple[str, BaseException | None]:
        cancelled = asyncio.ensure_future(done.wait())
        try:
            finished, _ = await asyncio.wait(
                {r.outcome, cancelled},
                timeout=config.BG_JOB_TIMEOUT_SECS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if r.outcome not in finished:
                # A rollback ends a harness run as an interrupt: the API refuses
                # rollback on harness threads, but a cancel by status reaches here.
                await self._stop(r, "stopped" if cancelled in finished else "timeout")
            return r.outcome.result()
        except asyncio.CancelledError:
            # The worker gave the run up: stop its turn before letting go.
            await asyncio.shield(self._stop(r, "stopped"))
            raise
        finally:
            cancelled.cancel()

    async def _stop(self, r: _Run, reason: str) -> None:
        r.stopping = reason
        program = self.program
        if program is not None and r.turn_id is not None:
            await program.send({"type": "stop", "turn_id": r.turn_id})
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(r.outcome), CANCEL_GRACE_SECS)
            return
        if program is not None:
            logger.warning(
                "Killing the harness program: its turn didn't stop",
                thread_id=self.thread_id,
                run_id=r.run_id,
            )
            program.kill()
            await asyncio.shield(r.outcome)
            return
        # No program will end the turn, so end the run here.
        r.finish(*self._stopped_outcome(r))

    async def _seed(self) -> None:
        # The row is the thread's state of record: a run elsewhere may have
        # changed it since this controller last committed. Changes not yet
        # stored go in first, as their events are already applied.
        if self.dirty:
            await self._commit()
        thread = await anext(await Threads.get(None, self.thread_id))
        interrupts = [i for group in (thread.get("interrupts") or {}).values() for i in group]
        projection = Projection(self.thread_id, thread.get("values"), interrupts)
        async with self._apply_lock:
            self.projection = projection

    async def _ensure_program(self, run: Run) -> Program:
        parking = self.program
        if parking is not None and parking.parking:
            # Items sent after `park` reach the next activation, so wait for this
            # one to exit, or to refuse.
            try:
                await asyncio.wait_for(parking.park_settled.wait(), PARK_WAIT_SECS)
            except TimeoutError:
                parking.kill()
                await parking.park_settled.wait()
        if self.program is not None and self.program.proc.returncode is None:
            return self.program
        if not config.HARNESS_COMMAND:
            raise ProgramStartFailed("LANGGRAPH_HARNESS_COMMAND is not set.")
        home = Path(config.HARNESS_HOME).expanduser() / self.thread_id
        workspace, state = home / "workspace", home / "state"
        workspace.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        configurable = run["kwargs"]["config"].get("configurable", {})
        attempt = 0
        while True:
            attempt += 1
            activation_id = str(uuid7())
            program = await Program.start(
                shlex.split(config.HARNESS_COMMAND),
                cwd=str(workspace),
                env=dict(os.environ),
            )
            self.program = program
            self._hello = asyncio.get_running_loop().create_future()
            self._spawn(self._pump(program))
            await program.send(
                {
                    "type": "activate",
                    "protocol": 2,
                    "activation_id": activation_id,
                    "thread_id": self.thread_id,
                    "assistant_id": str(run["assistant_id"]),
                    "config": {
                        "configurable": {
                            k: v
                            for k, v in configurable.items()
                            if not k.startswith(("__", "langgraph_"))
                        },
                    },
                    "paths": {"workspace": str(workspace), "state": str(state)},
                },
            )
            try:
                await asyncio.wait_for(asyncio.shield(self._hello), HELLO_TIMEOUT_SECS)
            except TimeoutError:
                program.kill()
                raise ProgramStartFailed(
                    f"The program didn't say hello within {HELLO_TIMEOUT_SECS:.0f} s: "
                    f"{program.stderr_tail}",
                ) from None
            except ProgramStartFailed:
                code = program.proc.returncode
                if code == EXIT_LOCKED and attempt < LOCKED_RETRIES:
                    # An earlier activation is still shutting down.
                    await asyncio.sleep(LOCKED_RETRY_SECS)
                    continue
                raise
            self._spawn(self._commit_loop(program))
            return program

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _pump(self, program: Program) -> None:
        try:
            async for event in program.events():
                async with self._apply_lock:
                    try:
                        await self._apply(event)
                    except Exception:
                        logger.exception(
                            "Failed to apply a harness event",
                            thread_id=self.thread_id,
                            event_type=event.get("type"),
                        )
        except asyncio.CancelledError:
            # The server is stopping. The next activation recovers what the
            # shutdown cuts off.
            program.shutdown(CANCEL_GRACE_SECS)
            raise
        code = await program.wait()
        async with self._apply_lock:
            await self._exited(program, code)

    async def _apply(self, e: dict[str, Any]) -> None:
        kind = e.get("type")
        oseq = e.get("oseq")
        if isinstance(oseq, int) and oseq <= self.applied_oseq:
            return
        r = self.run
        if kind == "hello":
            await self._on_hello(e)
        elif kind == "park.refused":
            if self.program is not None:
                self.program.parking = False
                self.program.park_settled.set()
            self._schedule_park()
        elif kind == "error":
            logger.warning("The harness program reported an error", event=e)
        elif kind == "control.ignored":
            logger.warning("The harness program ignored a control frame", event=e)
        elif kind == "ack":
            self._on_ack(e)
        elif kind == "turn.start":
            if r is not None and (
                r.run_id in (e.get("inputs") or [])
                or set(r.decisions.values()) & set(e.get("decisions") or [])
            ):
                r.turn_id = e["turn_id"]
        elif kind == "turn.end":
            owner = r.run_id if r is not None and r.turn_id == e.get("turn_id") else None
            reason = "timeout" if r is not None and r.stopping == "timeout" else None
            await self._publish_outs(
                owner,
                self.projection.end_turn(e["status"], reason),
            )
            if owner is not None and r is not None:
                r.finish(*self._turn_outcome(r, e))
        elif kind in ("schedule", "schedule.cancel"):
            logger.warning(
                "Harness program schedules aren't supported yet; ignoring",
                thread_id=self.thread_id,
                event_type=kind,
            )
        else:
            owner = r.run_id if r is not None and r.turn_id == e.get("turn_id") else None
            await self._publish_outs(owner, self.projection.apply(e))
        if isinstance(oseq, int):
            self.applied_oseq = oseq
            self.dirty = True

    async def _on_hello(self, e: dict[str, Any]) -> None:
        if (e.get("last_oseq") or 0) < self.applied_oseq:
            # The program's state is newer than what this controller saw: start over.
            self.applied_oseq = 0
        self.projection.interrupts = [
            interrupt_from_pending(p) for p in e.get("pending_interrupts") or []
        ]
        self.next_seq = (e.get("last_item_seq") or 0) + 1
        if self._hello is not None and not self._hello.done():
            self._hello.set_result(e)

    def _on_ack(self, e: dict[str, Any]) -> None:
        r = self.run
        if r is None or e.get("id") != r.run_id:
            return
        disposition = e.get("disposition")
        if not r.decisions:
            if disposition in ("handled", "ignored"):
                r.finish("success")
            elif disposition == "failed":
                r.finish(
                    "error",
                    MessageFailed(e.get("note") or "The program failed it."),
                )
            elif disposition == "started" and e.get("turn_id"):
                r.turn_id = e["turn_id"]
            return
        seq = e.get("item_seq")
        if seq in r.decisions:
            r.acks[seq] = disposition
            if disposition == "applied":
                applied = r.decisions[seq]
                self.projection.interrupts = [
                    i for i in self.projection.interrupts if i.get("id") != applied
                ]
            if len(r.acks) == len(r.decisions) and all(d == "stale" for d in r.acks.values()):
                r.finish(
                    "error",
                    StaleDecision("No interrupt the run answered was pending."),
                )

    @staticmethod
    def _turn_outcome(r: _Run, e: dict[str, Any]) -> tuple[str, BaseException | None]:
        status = e.get("status")
        if status in ("done", "paused"):
            return "success", None
        if status == "stopped":
            return ThreadController._stopped_outcome(r)
        return "error", ProgramError(e.get("error") or "The program's turn failed.")

    @staticmethod
    def _stopped_outcome(r: _Run) -> tuple[str, BaseException | None]:
        if r.stopping == "timeout":
            return "timeout", TimeoutError("The run timed out.")
        return "interrupted", None

    async def _exited(self, program: Program, code: int) -> None:
        current = self.program is program
        if current:
            self.program = None
        program.park_settled.set()
        # Nothing waits on this controller: let it go, and a later run seeds
        # a new one from the thread's row.
        if (
            current
            and self.run is None
            and not self._run_lock.locked()
            and _controllers.get(self.thread_id) is self
        ):
            del _controllers[self.thread_id]
        if self._hello is not None and not self._hello.done():
            self._hello.set_exception(
                ProgramStartFailed(
                    f"The program exited ({code}) before it took the run: {program.stderr_tail}",
                ),
            )
        if program.parked:
            logger.info("Harness program parked", thread_id=self.thread_id)
            return
        logger.warning(
            "Harness program exited without parking",
            thread_id=self.thread_id,
            exit_code=code,
        )
        r = self.run
        if r is None or r.outcome.done():
            return
        reason = r.stopping or "lost"
        owner = r.run_id if r.turn_id is not None else None
        await self._publish_outs(owner, self.projection.end_turn("error", reason))
        if r.stopping is not None:
            r.finish(*self._stopped_outcome(r))
        else:
            r.finish(
                "error",
                ProgramLost(
                    f"The program exited without parking (exit {code}): {program.stderr_tail}",
                ),
            )

    async def _publish_outs(self, run_id: str | None, outs: list[Out]) -> None:
        r = self.run
        for out in outs:
            # Values are live, and large: only a run that asked for them gets them.
            if out.mode == "values" and (
                run_id is None or r is None or "values" not in r.stream_modes
            ):
                continue
            await self._publish_one(run_id, out.mode, out.payload)

    async def _publish_one(self, run_id: str | None, mode: str, payload: Any) -> None:
        # Retried inside, under the same seq, so a retry is never stored twice.
        await Runs.Stream.publish(
            run_id,
            mode,
            json_dumpb(payload),
            self.thread_id,
            resumable=True,
            publisher_id=self._publisher_id,
            seq=next(self._seqs),
        )

    async def _commit(
        self,
        *,
        run_id: str | None = None,
        status: str | None = None,
        exception: BaseException | None = None,
        graph_id: str | None = None,
    ) -> None:
        """Store the thread's values, then ack the events they hold."""
        async with self._commit_lock:
            async with self._apply_lock:
                checkpoint = self.projection.checkpoint()
                oseq = self.applied_oseq
                self.dirty = False
            try:
                if run_id is not None:
                    await Threads.set_joint_status(
                        None,
                        self.thread_id,
                        run_id,
                        status or "success",
                        graph_id or "",
                        checkpoint,
                        exception,
                    )
                else:
                    await Threads.set_status(None, self.thread_id, checkpoint, None)
            except BaseException:
                self.dirty = True
                raise
            if self.program is not None and oseq:
                await self.program.send({"type": "events.ack", "oseq": oseq})

    async def _commit_loop(self, program: Program) -> None:
        while self.program is program:
            await asyncio.sleep(COMMIT_INTERVAL_SECS)
            if not self.dirty:
                continue
            try:
                await self._commit()
            except Exception:
                logger.exception(
                    "Failed to store a harness thread's values",
                    thread_id=self.thread_id,
                )

    def _schedule_park(self) -> None:
        if self._park is not None:
            self._park.cancel()
        self._park = asyncio.create_task(self._park_when_idle())

    async def _park_when_idle(self) -> None:
        await asyncio.sleep(IDLE_PARK_SECS)
        await self._send_park()

    async def _send_park(self) -> None:
        program = self.program
        if program is None or self.run is not None or self._run_lock.locked():
            return
        logger.info("Parking the idle harness program", thread_id=self.thread_id)
        # Set before the send, so a run that starts now waits for the outcome.
        program.parking = True
        program.park_settled.clear()
        await program.send({"type": "park"})


async def worker(run: Run, attempt: int) -> dict[str, Any]:
    """Run a harness run; returns what ``server.api.worker.worker`` returns."""
    return await get_controller(str(run["thread_id"])).execute(run, attempt)
