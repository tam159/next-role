"""A turn's status, the same for ``/transcript`` and the ``transcript`` stream.

A turn's status comes from its last run's, and a finished turn whose thread
still waits on its interrupts is paused. The page reads it once
(``page_status``). The stream starts a new turn running, moves it as its runs'
events arrive (``transition``), and replaces it with the page's turn when a run
ends.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, get_args

import structlog

from server.api.transcript.records import ACTIVE_TURN_STATUSES, TurnStatus

if TYPE_CHECKING:
    from server.api.schema import RunStatus

logger = structlog.stdlib.get_logger(__name__)

# ``interrupted`` is a run a multitask strategy cancelled. ``paused`` isn't a
# run status: it comes from the thread's pending interrupts.
_TURN_STATUS_FOR_RUN_STATUS: dict[RunStatus, TurnStatus] = {
    "pending": "queued",
    "running": "running",
    "success": "completed",
    "error": "error",
    "timeout": "error",
    "interrupted": "cancelled",
}


def turn_status(run_status: Any) -> TurnStatus:
    """A turn's status from its last run's."""
    status = _TURN_STATUS_FOR_RUN_STATUS.get(run_status)
    if status is None:
        logger.warning("Transcript turn has an unknown run status", status=run_status)
        return "completed"
    return status


def page_status(run_status: Any, *, has_pending_interrupts: bool) -> TurnStatus:
    """A turn's status on the page: its last run's, or paused when that run
    finished and the turn holds the thread's pending interrupts."""
    status = turn_status(run_status)
    if has_pending_interrupts and status not in ACTIVE_TURN_STATUSES:
        return "paused"
    return status


TurnMove = Literal["run_joined", "run_restarted", "interrupted", "run_failed"]

_ANY: frozenset[TurnStatus] = frozenset(get_args(TurnStatus))

# Each move: the statuses it moves a turn from, and the status it moves it to.
_MOVES: dict[TurnMove, tuple[frozenset[TurnStatus], TurnStatus]] = {
    "run_joined": (_ANY, "running"),
    # A seeded run starts: a queued turn starts, and an earlier run's replayed
    # failure doesn't end the turn.
    "run_restarted": (_ANY - {"running"}, "running"),
    "interrupted": (frozenset({"running"}), "paused"),
    # A failed run ends its turn. A cancelled one gets its status from its end.
    "run_failed": (_ANY, "error"),
}


def transition(current: TurnStatus, move: TurnMove) -> TurnStatus | None:
    """The status ``move`` gives a turn in ``current``, or None when it leaves
    the turn as it is."""
    allowed, to = _MOVES[move]
    return to if current in allowed else None
