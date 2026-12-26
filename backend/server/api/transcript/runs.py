"""Facts the transcript reads off a run: whether it starts a turn, what it was
sent, and where it forks from. The page and the stream both read runs through
these, so they agree."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from server.api.transcript import convert
from server.api.transcript.history import MESSAGES, config_checkpoint_id
from server.api.transcript.input_ids import (
    input_message_id,
    is_message_dict,
    with_id,
)

if TYPE_CHECKING:
    from server.api.schema import Run, RunStatus

ACTIVE_RUN_STATUSES: frozenset[RunStatus] = frozenset({"pending", "running"})


def turn_id(runs: list[Run]) -> str:
    """A turn's id: the run that started it."""
    return str(runs[0]["run_id"])


def run_kwargs(run: Run) -> dict[str, Any]:
    return run.get("kwargs") or {}


def is_queued(run: Run) -> bool:
    return run.get("status") == "pending"


def is_active(run: Run) -> bool:
    return run.get("status") in ACTIVE_RUN_STATUSES


def starts_turn(run: Run) -> bool:
    kwargs = run_kwargs(run)
    return not kwargs.get("command") and kwargs.get("input") is not None


def fork_checkpoint(run: Run) -> str | None:
    return config_checkpoint_id(run_kwargs(run).get("config"))


def input_messages(run: Run) -> list[dict[str, Any]]:
    """A run's input messages as sent, with the ids the worker gives them."""
    return [message for message, _ in sent_messages(run)]


def sent_messages(run: Run) -> list[tuple[dict[str, Any], Any]]:
    """A run's input messages with the ids the worker gives them, and the id
    each was sent with, if any."""
    run_input = run_kwargs(run).get("input")
    value = run_input.get(MESSAGES) if isinstance(run_input, dict) else None
    items = value if isinstance(value, list) else [value]
    sent = []
    for index, item in enumerate(items):
        message = with_id(item, input_message_id(str(run["run_id"]), MESSAGES, index))
        if is_message_dict(message):
            sent.append((message, item.get("id") if isinstance(item, dict) else None))
    return sent


def resent_count(sent: list[dict[str, Any]]) -> int:
    """How many of a run's input messages resend an earlier conversation: the
    ones up to its last non-human message, when human ones follow it."""
    for index in range(len(sent) - 1, -1, -1):
        if convert.message_type(sent[index]) != "human":
            return index + 1 if index + 1 < len(sent) else 0
    return 0
