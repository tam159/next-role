"""Save how long each subagent took, so its card can still show it after a reload.

The frontend can only time a subagent it watched from the start. Here the time is
added to the artifact of the `task` result, which is stored with the conversation
and never sent to the model. Subagents that run in the background need none of
this: they are runs of their own, and the server records when those start and end.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator

#: Artifact key the cards read (``frontend/src/app/components/SubagentCard.tsx``).
DURATION_KEY = "duration_ms"

#: Calls paused for an approval that nobody ever answers are forgotten beyond this.
_MAX_PAUSED = 1000


def _with_duration(result: Any, tool_call_id: str, duration_ms: int) -> Any:  # noqa: ANN401
    """Return ``result`` with the time on the call's own tool message."""

    def timed(message: Any) -> Any:  # noqa: ANN401
        if not isinstance(message, ToolMessage) or message.tool_call_id != tool_call_id:
            return message
        # deepagents keeps the subagent's checkpoint namespace here; the SDK reads it.
        artifact = message.artifact or {}
        if not isinstance(artifact, dict):
            return message
        return message.model_copy(update={"artifact": {**artifact, DURATION_KEY: duration_ms}})

    if isinstance(result, ToolMessage):
        return timed(result)
    if not isinstance(result, Command) or not isinstance(result.update, dict):
        return result
    messages = result.update.get("messages")
    if not isinstance(messages, list):
        return result
    update = {**result.update, "messages": [timed(m) for m in messages]}
    return Command(graph=result.graph, update=update, resume=result.resume, goto=result.goto)


class SubagentTimingMiddleware(AgentMiddleware):
    """Time every `task` call of the main agent."""

    def __init__(self) -> None:
        """Start with no calls in progress."""
        super().__init__()
        self._started: dict[str, float] = {}

    @contextmanager
    def _timing(self, call_id: str) -> Generator[Callable[[], int]]:
        """Time the block; yields a function that returns the milliseconds so far."""
        # A subagent that waits for an approval ends the call and repeats it after
        # the answer. The first start counts, as it does on the live card.
        started = self._started.pop(call_id, None) or time.monotonic()
        try:
            yield lambda: round((time.monotonic() - started) * 1000)
        except GraphBubbleUp:
            self._started[call_id] = started
            if len(self._started) > _MAX_PAUSED:
                del self._started[next(iter(self._started))]
            raise

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:  # noqa: ANN401
        """Run the call and note its time. Leaves other tools alone."""
        call = request.tool_call
        if call["name"] != "task":
            return handler(request)
        with self._timing(call["id"]) as elapsed_ms:
            result = handler(request)
            return _with_duration(result, call["id"], elapsed_ms())

    async def awrap_tool_call(
        self,
        request: Any,  # noqa: ANN401
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:  # noqa: ANN401
        """Async version of `wrap_tool_call`, which the agent server uses."""
        call = request.tool_call
        if call["name"] != "task":
            return await handler(request)
        with self._timing(call["id"]) as elapsed_ms:
            result = await handler(request)
            return _with_duration(result, call["id"], elapsed_ms())
