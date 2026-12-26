"""When a transcript stream's view stops matching the thread's branch.

Most changes that move the thread's head reach the stream as an event, so the
replay finds them: a state update, a rollback, or a run started from a
checkpoint other than the tip of the run before it. Deleting a run sends no
event, and a page read before a fork run's first checkpoint still shows the old
branch, so the checkpoint a client's view ends at must also be on the head's
branch. Each change ends the stream with a ``reset``, and the client rereads
the page.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.api.transcript.events import (
    QueueChange,
    Rollback,
    RunStarted,
    StateUpdate,
)
from server.api.transcript.runs import fork_checkpoint

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from server.api.schema import Run
    from server.api.transcript import records
    from server.api.transcript.cursor import Cursor
    from server.api.transcript.events import Event
    from server.api.transcript.projection import Projection


@dataclass(frozen=True)
class Apply:
    """An event the projection takes, with the run it starts if it starts one
    the projection doesn't have."""

    started: Run | None = None


class Reset(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class BranchGuard:
    projection: Projection
    get_run: Callable[[str], Awaitable[Run | None]]
    # Whether a checkpoint is the newest one a run wrote, past its input.
    is_tip: Callable[[str, str], Awaitable[bool]]
    has_checkpoint: Callable[[str], Awaitable[bool]]
    # Whether the head descends from a checkpoint; None when it's too far back.
    descends: Callable[[str, str], Awaitable[bool | None]]
    # Whether the seed holds as many turns as it may, so older ones exist.
    seed_full: bool = False
    # The runs of the latest event and of the one before it from another run.
    current_run: str | None = None
    previous_run: str | None = None

    async def check_head(self, client_head: str | None, head: str | None) -> None:
        """Raise ``Reset`` if the checkpoint a client's view ends at isn't on
        the head's branch: it was deleted with its run, or the head moved off
        it, as when the page the client read was older than an edit."""
        if not client_head or client_head == head:
            return
        # No head: the thread's only runs were deleted.
        if not head or not await self.has_checkpoint(client_head):
            raise Reset("branch")
        # Too far back to tell: a fork after it is in the replay, where
        # ``check`` finds it.
        if await self.descends(head, client_head) is False:
            raise Reset("branch")

    async def check(self, event: Event, cursor: Cursor) -> Apply | None:
        """Raise ``Reset`` if an event takes the thread off the client's branch.

        Returns None for an event the client has that the projection must not
        see: a state update, or a run the seed lacks.
        """
        run_id = event.run_id
        self._saw(run_id)
        seen, in_seed = cursor.seen(event), cursor.in_seed(event)
        outside_seed = self._outside_seed(run_id, in_seed)
        if seen and (isinstance(event, StateUpdate) or outside_seed):
            return None
        if outside_seed:
            if await self._refused(run_id):
                return None
            # The run is off the branch, or older than the seed's turns.
            raise Reset("backlog" if self.seed_full else "branch")
        if isinstance(event, StateUpdate):
            raise Reset("branch")
        if (
            isinstance(event, Rollback)
            and self.projection.knows_run(run_id)
            and not self.projection.is_finished(run_id)
        ):
            # The run and its checkpoints are deleted.
            raise Reset("branch")
        if not isinstance(event, RunStarted):
            return Apply()
        started = event.started
        if self.projection.knows_run(started):
            if not seen:
                # The seed has this run, but the client's branch must lead to it too.
                await self._check_fork(started, await self.get_run(started))
            return Apply()
        run = await self.get_run(started)
        await self._check_fork(started, run)
        if (
            run is not None
            and run.get("multitask_strategy") == "rollback"
            and self.projection.has_active_turn()
        ):
            raise Reset("branch")
        return Apply(run)

    async def check_end(self, run_id: str, stored: records.Turn | None) -> None:
        """Raise ``Reset`` if a run's end leaves the client's view off the
        branch.

        A run the projection never had, because the seed missed it, is fine
        unless it started from a checkpoint other than the view's tip, as an
        edit does. A run in the view with no stored turn was deleted, as after
        a rollback.
        """
        if not self.projection.knows_run(run_id):
            runs = self.projection.runs()
            if runs:
                await self._check_fork(run_id, await self.get_run(run_id), runs[-1])
            return
        if stored is None and await self.get_run(run_id) is None:
            raise Reset("branch")

    async def check_left_queue(self, event: QueueChange, cursor: Cursor) -> None:
        """Raise ``Reset`` if a run left the queue after the client's position
        and the seed has no turn for it: a rollback deleted it, which no record
        removes from the client's view, or it's older than the seed's turns."""
        run_id = event.queued_run
        if cursor.seen(event) or self.projection.knows_run(run_id):
            return
        if self.seed_full and await self.get_run(run_id) is not None:
            raise Reset("backlog")
        raise Reset("branch")

    async def _refused(self, run_id: str | None) -> bool:
        """Whether a run the seed lacks is an answer strict resume refused,
        which no turn holds."""
        if run_id is None:
            return False
        if run_id not in self.projection.refused_runs:
            run = await self.get_run(run_id)
            if run is None or not run.get("refused_resume"):
                return False
            self.projection.refused_runs.add(run_id)
        return True

    def _saw(self, run_id: str | None) -> None:
        """Note the run of every event, skipped ones included."""
        if run_id is not None and run_id != self.current_run:
            self.previous_run, self.current_run = self.current_run, run_id

    def _outside_seed(self, run_id: str | None, in_seed: bool) -> bool:
        return in_seed and run_id is not None and not self.projection.knows_run(run_id)

    def _run_before(self, run_id: str) -> str | None:
        """The run a starting run follows: the one behind the events before it.

        Without those events, the run before it in the projection's turns.
        """
        if self.current_run is not None and self.current_run != run_id:
            return self.current_run
        if self.previous_run is not None:
            return self.previous_run
        runs = self.projection.runs()
        before = runs[: runs.index(run_id)] if run_id in runs else runs
        return before[-1] if before else None

    async def _check_fork(
        self,
        run_id: str,
        run: Run | None,
        last: str | None = None,
    ) -> None:
        last = last or self._run_before(run_id)
        if (
            run is not None
            and (fork := fork_checkpoint(run))
            and last is not None
            and not await self.is_tip(fork, last)
        ):
            raise Reset("branch")
