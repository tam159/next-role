"""The thread stream's relayed events, as the transcript stream reads them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import meteorjson

from server.api.errors import UNKNOWN_INTERRUPT_ERROR

_SKIPPED = frozenset({"heartbeat", "gap"})
_QUEUE_STATUSES = frozenset({"pending", "interrupted", "deleted"})


@dataclass(frozen=True)
class Event:
    # The relayed event's name, its mode and the namespace after it.
    name: str
    mode: str
    namespace: str
    data: Any
    # The run that published it; None for thread-wide events.
    run_id: str | None
    stream_id: str | None
    # The relayed message's size in bytes.
    size: int


@dataclass(frozen=True)
class RunStarted(Event):
    """A run's first attempt starts."""

    started: str


@dataclass(frozen=True)
class RunDone(Event):
    """A run ends; its stored turn is what ``/transcript`` shows."""


@dataclass(frozen=True)
class StateUpdate(Event):
    """The thread's state was changed outside a run."""


@dataclass(frozen=True)
class RunError(Event):
    """A run failed or was cancelled."""


@dataclass(frozen=True)
class Cancelled(RunError):
    """A run was cancelled without rollback; its end gives its turn's status."""


@dataclass(frozen=True)
class Rollback(RunError):
    """A run was cancelled with rollback: it and its checkpoints are deleted."""


@dataclass(frozen=True)
class Refused(RunError):
    """Strict resume refused a run's answer before anything ran."""


@dataclass(frozen=True)
class QueueChange(Event):
    """A ``run_status`` event that may change the queue: a run is pending, or
    was cancelled or deleted, which a run that never started has no other event
    for. It's published for the whole thread, so ``run_id`` is None."""

    queued_run: str
    status: str

    @property
    def queued(self) -> bool:
        return self.status == "pending"


@dataclass(frozen=True)
class Chunk(Event):
    pass


@dataclass(frozen=True)
class Updates(Event):
    """What each node stored, and interrupts."""


@dataclass(frozen=True)
class Custom(Event):
    pass


def classify(
    event: bytes,
    message: bytes | None,
    stream_id: bytes | None,
    run_id: Any,
) -> Event | None:
    """Type a relayed event; None for one with nothing to read."""
    name = event.decode()
    if name in _SKIPPED:
        return None
    data = meteorjson.loads(message) if message else None
    mode, _, namespace = name.partition("|")
    fields: dict[str, Any] = {
        "name": name,
        "mode": mode,
        "namespace": namespace,
        "data": data,
        # Thread-wide events, such as ``state_update``, carry ``*``.
        "run_id": str(run_id) if run_id and run_id != "*" else None,
        "stream_id": stream_id.decode() if stream_id else None,
        "size": len(message or b""),
    }
    is_dict = isinstance(data, dict)
    if mode == "metadata" and is_dict:
        if data.get("attempt") == 1 and data.get("run_id"):
            return RunStarted(**fields, started=str(data["run_id"]))
        if not namespace and data.get("status") == "run_done":
            return RunDone(**fields)
    if mode == "state_update":
        return StateUpdate(**fields)
    if mode == "run_status":
        status = data.get("status") if is_dict else None
        if status not in _QUEUE_STATUSES or not data.get("run_id"):
            # A started run's own events say the rest.
            return None
        return QueueChange(**fields, queued_run=str(data["run_id"]), status=status)
    if mode == "error":
        if not namespace and is_dict and data.get("error") == "UserRollback":
            return Rollback(**fields)
        if not namespace and is_dict and data.get("error") == "UserInterrupt":
            return Cancelled(**fields)
        if not namespace and is_dict and data.get("error") == UNKNOWN_INTERRUPT_ERROR:
            return Refused(**fields)
        return RunError(**fields)
    if mode == "messages":
        return Chunk(**fields)
    if mode == "updates":
        return Updates(**fields)
    if mode == "custom":
        return Custom(**fields)
    return Event(**fields)
