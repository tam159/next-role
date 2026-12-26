"""The runs on a thread's active branch, grouped into turns, newest first.

Turns come from the run table, newest first. A run with input starts a turn,
and a run without input (a resume) continues the one before it. A run created
from a checkpoint skips the runs between that checkpoint and itself. An answer
that strict resume refused changed nothing, so no turn holds its run.

A delayed run that never started sits where it was requested rather than where
it was due.

A turn the head's messages don't hold is checked against the checkpoint the
next turn started from. Off the branch, the walk follows the branch from the
run that checkpoint descends from.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from server.api.grpc.ops import Runs
from server.api.transcript.codec import Resume
from server.api.transcript.history import (
    NO_RUN,
    ThreadHistory,
    checkpoint_id,
    config_checkpoint_id,
)
from server.api.transcript.runs import (
    fork_checkpoint,
    is_active,
    run_kwargs,
    starts_turn,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from datetime import datetime

    from langgraph.types import StateSnapshot

    from server.api.schema import Run
    from server.grpc_common.proto import core_api_pb2 as pb

# Runs per Runs.search call. The first call asks for one more run than the
# page has turns, and each later one asks for twice as many, up to this.
MAX_RUN_BATCH = 100


@dataclass(frozen=True)
class _Start:
    """What a turn's first run says about where the turn started."""

    run_id: str
    fork: str | None
    active: bool

    @classmethod
    def of(cls, runs: list[Run]) -> _Start:
        run = runs[0]
        return cls(str(run["run_id"]), fork_checkpoint(run), is_active(run))


class BranchRuns:
    """The runs on the head's branch, as each turn's runs, oldest first."""

    def __init__(
        self,
        history: ThreadHistory,
        head: StateSnapshot,
        auth_filters: list[pb.AuthFilter],
        *,
        first_batch: int,
        on_batch: Callable[[list[Run]], None] | None = None,
        on_skip: Callable[[Run], None] | None = None,
    ) -> None:
        self.history = history
        self.head = head
        self.auth_filters = auth_filters
        self.first_batch = first_batch
        self.on_batch = on_batch
        self.on_skip = on_skip
        # The run the walk skips to, and whether it skips that run too.
        self._skip_until: str | None = None
        self._skip_writer = False
        # The last turn kept, which the next turn is checked against.
        self._newer: _Start | None = None
        # Where the run search starts, for a resumed walk.
        self._before: tuple[datetime, UUID] | None = None
        # Delayed runs that never started, waiting for the walk to pass the
        # time they were requested, newest first.
        self._delayed: list[tuple[tuple[datetime, UUID], Run]] = []
        # The runs the walk took out of the run table's order.
        self._moved: set[str] = set()
        self._landed: dict[str, bool] = {}

    def resume(self, turn_id: str, resume: Resume) -> None:
        """Continue the walk where the page before stopped, after the cursor
        turn."""
        self._before = (resume.created_at, UUID(turn_id))
        self._skip_until, self._skip_writer = resume.skip_until, resume.skip_writer
        self._newer = _Start(turn_id, resume.fork, resume.active)

    def resume_state(
        self,
        runs: list[Run],
        *,
        last_before: str | None,
        first_after: str | None,
        held: bool,
    ) -> Resume | None:
        """Where the walk stands once the turn of ``runs`` is placed, with
        where its messages end, or None when the next page has to walk from
        the newest run."""
        created_at = runs[0].get("created_at")
        if created_at is None or self._delayed or self.moved(runs):
            return None
        start = _Start.of(runs)
        return Resume(
            created_at=created_at,
            last_before=last_before,
            first_after=first_after,
            held=held,
            skip_until=self._skip_until,
            skip_writer=self._skip_writer,
            fork=start.fork,
            active=start.active,
        )

    def kept(self, runs: list[Run]) -> None:
        """Note the turn of ``runs`` as kept: the next, older turn is checked
        against it."""
        self._newer = _Start.of(runs)

    def moved(self, runs: list[Run]) -> bool:
        """Whether the walk took a turn's run out of the run table's order."""
        return str(runs[0]["run_id"]) in self._moved

    async def turns(self) -> AsyncIterator[list[Run]]:
        """Each turn's runs, oldest first, newest turn first. A turn ``keeps``
        rejects moves the walk, so the next turn comes after that."""
        pending: list[Run] = []
        async for run in self._runs():
            if self._skip_until == NO_RUN:
                break
            run_id = str(run["run_id"])
            drop = False
            if self._skip_until is not None:
                if run_id != self._skip_until:
                    self._skipped(run)
                    continue
                self._skip_until = None
                drop = self._skip_writer
            if run.get("refused_resume"):
                continue
            # A dropped run's own fork still decides which older runs count.
            if fork := fork_checkpoint(run):
                writer, writer_is_input = await self.history.writer(fork)
                if writer != run_id:
                    self._follow(writer, writer_is_input)
            if drop:
                self._skipped(run)
                continue
            if run_id in self._moved and starts_turn(run):
                # It never ran, so the runs after it continue the turn before it.
                yield [run]
                continue
            pending.insert(0, run)
            if starts_turn(run):
                yield pending
                pending = []
        if pending:
            yield pending

    async def keeps(self, runs: list[Run]) -> bool:
        """Whether a turn the head doesn't hold is on the head's branch.

        The checkpoint the next turn started from (the head, for the newest turn)
        descends from the turn's own last checkpoint when it is. When it isn't,
        the walk follows the branch from the run that checkpoint descends from.
        """
        newer = self._newer
        anchor, forked = (
            await self._started_from(newer)
            if newer is not None
            else (checkpoint_id(self.head), False)
        )
        if anchor is None:
            return True
        turn_id = str(runs[0]["run_id"])
        writer, writer_is_input = await self.history.writer(anchor)
        run_ids = {str(r["run_id"]) for r in runs}
        # Another run's input checkpoint holds the state that run started from.
        while writer_is_input and writer not in run_ids:
            started = await self.history.last_checkpoint(
                writer,
                source="input",
                channels=(),
            )
            parent = config_checkpoint_id(started.parent_config) if started else None
            writer, writer_is_input = (
                await self.history.writer(parent) if parent else (NO_RUN, False)
            )
        # A newer turn or a state update that starts from a turn's own input
        # checkpoint replaced it (an edit or a rewind), unless it continued
        # after the turn was cancelled before its input reached state. A turn
        # still running wasn't replaced: its run can write past the head the
        # page read.
        replaced = (
            (newer is not None or not is_active(runs[-1]))
            and writer_is_input
            and writer == turn_id
            and (forked or await self._reached_state(turn_id))
        )
        if writer in run_ids and not replaced:
            return True
        # A turn whose run was cancelled or failed before writing a checkpoint
        # isn't on any branch, so it stays where the run table puts it.
        if await self.history.last_checkpoint(turn_id, channels=()) is None:
            return True
        if writer not in run_ids:
            self._follow(writer, writer_is_input)
        return False

    async def _reached_state(self, run_id: str) -> bool:
        """Whether a run wrote past its input checkpoint, which holds the input
        only in ``__start__``."""
        last = await self.history.last_checkpoint(run_id, channels=())
        return last is not None and (last.metadata or {}).get("source") != "input"

    async def _runs(self) -> AsyncIterator[Run]:
        """The thread's runs newest first: by ``created_at``, which is a delayed
        run's due time, except that one that never started goes where it was
        requested."""
        async for run in _runs_newest_first(
            self.history.thread_id,
            self.auth_filters,
            self.first_batch,
            self._before,
            self.on_batch,
        ):
            while self._delayed and self._delayed[0][0] > _position(run):
                yield self._delayed.pop(0)[1]
            requested = await self._requested(run)
            if requested is None:
                yield run
                continue
            self._moved.add(str(run["run_id"]))
            self._delayed.append((requested, run))
            self._delayed.sort(key=lambda delayed: delayed[0], reverse=True)
        while self._delayed:
            yield self._delayed.pop(0)[1]

    async def _requested(self, run: Run) -> tuple[datetime, UUID] | None:
        """Where a delayed run that never started was requested, or None."""
        config = run_kwargs(run).get("config") or {}
        after = (config.get("configurable") or {}).get("__after_seconds__")
        if not after or is_active(run) or await self.landed(run):
            return None
        return run["created_at"] - timedelta(seconds=after), UUID(str(run["run_id"]))

    async def landed(self, run: Run) -> bool:
        """Whether a run has started: it's running, or wrote a checkpoint,
        as every run that succeeded did. A drained run goes back to pending
        after writing some."""
        if run.get("status") in ("running", "success"):
            return True
        run_id = str(run["run_id"])
        if run_id not in self._landed:
            snapshot = await self.history.last_checkpoint(run_id, channels=())
            self._landed[run_id] = snapshot is not None
        return self._landed[run_id]

    def _skipped(self, run: Run) -> None:
        if self.on_skip is not None:
            self.on_skip(run)

    def _follow(self, writer: str | None, writer_is_input: bool) -> None:
        """Skip the runs newer than ``writer``, and ``writer`` itself if the
        branch starts from its input."""
        self._skip_until, self._skip_writer = writer, writer_is_input

    async def _started_from(self, start: _Start) -> tuple[str | None, bool]:
        """The checkpoint a turn's first run started from, and whether the run
        forked from it. A queued run hasn't started, so the head stands in for
        where it will."""
        if start.fork:
            return start.fork, True
        first = await self.history.last_checkpoint(
            start.run_id,
            source="input",
            channels=(),
        )
        if first is not None:
            return config_checkpoint_id(first.parent_config), False
        if start.active:
            return checkpoint_id(self.head), False
        return None, False


def _position(run: Run) -> tuple[datetime, UUID]:
    return run["created_at"], UUID(str(run["run_id"]))


async def _runs_newest_first(
    thread_id: str,
    auth_filters: list[pb.AuthFilter],
    first_batch: int,
    before: tuple[datetime, UUID] | None,
    on_batch: Callable[[list[Run]], None] | None,
) -> AsyncIterator[Run]:
    size = min(first_batch, MAX_RUN_BATCH)
    while True:
        batch = [
            run
            async for run in await Runs.search(
                None,
                UUID(thread_id),
                limit=size,
                before=before,
                auth_filters=auth_filters,
            )
        ]
        if on_batch is not None:
            on_batch(batch)
        for run in batch:
            yield run
        if len(batch) < size:
            return
        before = _position(batch[-1])
        size = min(size * 2, MAX_RUN_BATCH)
