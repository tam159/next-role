"""A page of the turns on a thread's active branch, and what each one holds.

A thread's transcript follows five rules:

1. A thread's active branch is a list of runs (``branch``).
2. A run with input starts a turn, and the resumes after it continue that turn
   (``branch``).
3. Each turn owns a slice of the thread's messages, and some of that slice is
   its input (``placement``).
4. A turn's status comes from its last run and its open interrupts (``status``).
5. A turn renders as its inputs plus its items (``convert``).

This module applies rules 1 to 3 to a page at a time, newest turn first, and
reads each turn into a ``Turn``; ``builder`` applies rules 4 and 5. The
``transcript`` stream (``projection``) applies the same rules one event at a
time.

The head's messages before the thread's first turn belong to no run. They come
last, as a turn with the thread's id and no runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

from server.api.transcript import convert
from server.api.transcript.branch import BranchRuns
from server.api.transcript.codec import Cursor, Resume
from server.api.transcript.history import (
    ThreadHistory,
    interrupts_of,
    messages_of,
)
from server.api.transcript.placement import FullWalk, Placement
from server.api.transcript.runs import (
    input_messages,
    is_active,
    is_queued,
    run_kwargs,
    turn_id,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from langgraph.types import StateSnapshot

    from server.api.schema import Run
    from server.api.transcript.records import InputStatus, ToolCallItem
    from server.grpc_common.proto import core_api_pb2 as pb


@dataclass(frozen=True)
class ResolvedInterrupt:
    interrupt: dict[str, Any]
    command: Any
    # The tool calls it gated, as they were when its run paused.
    call_ids: tuple[str | None, ...]


@dataclass(frozen=True)
class Turn:
    """What a turn on the page holds."""

    # Oldest first.
    runs: tuple[Run, ...]
    messages: tuple[dict[str, Any], ...]
    # Ids of the messages among ``messages`` that are the turn's input.
    input_ids: frozenset[str]
    input_status: InputStatus
    # Interrupts a resume in this turn answered.
    resolved_interrupts: tuple[ResolvedInterrupt, ...]
    # The head's pending interrupts, for the turn of the run that wrote it.
    pending_interrupts: tuple[dict[str, Any], ...]

    @property
    def id(self) -> str:
        return str(self.runs[0]["run_id"])


async def resolve_turns(
    history: ThreadHistory,
    head: StateSnapshot,
    auth_filters: list[pb.AuthFilter],
    *,
    cursor: Cursor | None,
    limit: int,
) -> tuple[list[Turn], list[dict[str, Any]], Cursor | None]:
    """Up to ``limit`` turns after ``cursor``'s turn (from the newest when
    None), newest first, the messages from before the thread's first turn when
    this is the last page, and the next page's cursor when older turns follow.
    Those messages count as one turn toward ``limit``.

    A cursor that carries where its page's walk stopped continues from there;
    one that only names its turn walks from the newest run to it. A cursor
    turn that's no longer on the active branch is a 410.
    """
    if cursor is not None and cursor.resume is not None:
        try:
            return await _resolve(history, head, auth_filters, cursor, limit, True)
        except FullWalk:
            pass
    return await _resolve(history, head, auth_filters, cursor, limit, False)


async def _resolve(
    history: ThreadHistory,
    head: StateSnapshot,
    auth_filters: list[pb.AuthFilter],
    cursor: Cursor | None,
    limit: int,
    resumed: bool,
) -> tuple[list[Turn], list[dict[str, Any]], Cursor | None]:
    resolver = _TurnResolver(history, head, auth_filters, first_batch=limit + 1)
    try:
        return await _resolve_with(resolver, history, cursor, limit, resumed)
    finally:
        await resolver.placement.close()


async def _resolve_with(
    resolver: _TurnResolver,
    history: ThreadHistory,
    cursor: Cursor | None,
    limit: int,
    resumed: bool,
) -> tuple[list[Turn], list[dict[str, Any]], Cursor | None]:
    if resumed and cursor is not None and cursor.resume is not None:
        resolver.resume(cursor.turn_id, cursor.resume)
    # Each turn as its runs, oldest first.
    newer: list[list[Run]] = []
    page: list[list[Run]] = []
    older: list[Run] | None = None
    next_resume: Resume | None = None
    found = cursor is None or resumed
    async for runs in resolver.turns():
        if not found:
            newer.append(runs)
            found = cursor is not None and turn_id(runs) == cursor.turn_id
            continue
        if len(page) < limit:
            page.append(runs)
            if len(page) == limit:
                next_resume = resolver.resume_state(runs)
            continue
        older = runs
        break
    if not found:
        raise HTTPException(
            status_code=410,
            detail="The cursor's turn is no longer on the thread's active branch. "
            "Read the first page again.",
        )
    if resumed and not page:
        # Only the messages before the first turn are left, and where they
        # end depends on how the first turn's input resent them.
        raise FullWalk
    before_first: list[dict[str, Any]] = []
    more = older is not None
    if not more:
        oldest = next(
            (r for r in reversed([*newer, *page]) if not resolver.branch_runs.moved(r)),
            None,
        )
        if oldest is not None:
            resolver.placement.start_after_resent(oldest)
        before_first = resolver.placement.before_first(oldest)
        if before_first and len(page) == limit:
            before_first, more = [], True
    turns = [
        await resolver.contents(
            runs,
            previous=page[index + 1] if index + 1 < len(page) else older,
            newest=cursor is None and index == 0,
        )
        for index, runs in enumerate(page)
    ]
    next_cursor = Cursor(history.thread_id, turns[-1].id, next_resume) if more else None
    return turns, before_first, next_cursor


class _TurnResolver:
    """Walks the turns on the head's branch newest first, places each one in
    the head's messages, and reads what each one holds."""

    def __init__(
        self,
        history: ThreadHistory,
        head: StateSnapshot,
        auth_filters: list[pb.AuthFilter],
        *,
        first_batch: int,
    ) -> None:
        self.history = history
        self.head = head
        self.placement = Placement(history, head, prefetch=first_batch)
        self.branch_runs = BranchRuns(
            history,
            head,
            auth_filters,
            first_batch=first_batch,
            on_batch=self.placement.prefetch,
            on_skip=self.placement.skip,
        )

    def resume(self, turn_id: str, resume: Resume) -> None:
        """Continue the walk where the page before stopped, after the cursor
        turn."""
        self.placement.resume(resume)
        self.branch_runs.resume(turn_id, resume)

    def resume_state(self, runs: list[Run]) -> Resume | None:
        """Where the walk stands once the turn of ``runs`` is placed, or None
        when the next page has to walk from the newest run."""
        point = self.placement.resume_point()
        if point is None:
            return None
        last_before, first_after, held = point
        return self.branch_runs.resume_state(
            runs,
            last_before=last_before,
            first_after=first_after,
            held=held,
        )

    async def turns(self) -> AsyncIterator[list[Run]]:
        """The runs of each turn on the branch, newest turn first, each placed
        in the head's messages."""
        async for runs in self.branch_runs.turns():  # rules 1 and 2
            span = await self.placement.locate(runs)  # rule 3
            if span.start is None and not is_queued(runs[-1]):
                # The head lacks the turn: it's off the branch, or its
                # messages are stored under other ids.
                if not await self.branch_runs.keeps(runs):
                    continue
                await self.placement.locate_sent(runs, span)
            self.branch_runs.kept(runs)
            self.placement.hold(runs, span)
            yield runs

    async def contents(
        self,
        runs: list[Run],
        *,
        previous: list[Run] | None,
        newest: bool,
    ) -> Turn:
        """What the turn of ``runs`` holds; ``previous`` is the turn before it,
        if any."""
        messages = self.placement.messages(runs)
        input_ids = self.placement.input_ids(runs)
        # An edit reusing a stored id can be placed with none of its input.
        in_head = messages is not None and any(m.get("id") in input_ids for m in messages)
        if messages is None:
            if is_queued(runs[-1]):
                messages = []
            else:
                messages = await self._messages_added(runs, previous)
        if not messages:
            messages = input_messages(runs[0])
        pending = interrupts_of(self.head) if self._holds_head(runs, newest) else []
        return Turn(
            runs=tuple(runs),
            messages=tuple(messages),
            input_ids=input_ids,
            input_status=await self._input_status(runs[0], in_head=in_head),
            resolved_interrupts=tuple(
                await self._resolved_interrupts(runs, messages, pending),
            ),
            pending_interrupts=tuple(pending),
        )

    async def _input_status(self, run: Run, *, in_head: bool) -> InputStatus:
        if is_queued(run) and not await self.branch_runs.landed(run):
            return "queued"
        # The head holding the input proves delivery even after keep_latest
        # pruning removed the run's own checkpoints.
        if in_head or is_active(run) or run.get("status") == "success":
            return "delivered"
        if await self.placement.input_delivered(run):
            return "delivered"
        return "undelivered"

    def _holds_head(self, runs: list[Run], newest: bool) -> bool:
        """Whether the head's pending interrupts belong to the turn of
        ``runs``: the turn of the run that wrote the head, which a newer
        delayed run that never started doesn't change. A head no run wrote
        goes to the newest turn."""
        writer = (self.head.metadata or {}).get("run_id")
        if writer is None:
            return newest
        return any(str(run["run_id"]) == str(writer) for run in runs)

    async def _messages_added(
        self,
        runs: list[Run],
        previous: list[Run] | None,
    ) -> list[dict[str, Any]]:
        end = await self.history.last_checkpoint(str(runs[-1]["run_id"]))
        if previous is None:
            before = None
        elif self.branch_runs.moved(previous):
            before, _ = await self.placement.input_step(runs[0])
        else:
            before = await self.history.last_checkpoint(str(previous[-1]["run_id"]))
        seen = {m.get("id") for m in messages_of(before)}
        added = [m for m in messages_of(end) if m.get("id") not in seen]
        return [m for m in added if not convert.is_summary(m)]

    async def _resolved_interrupts(
        self,
        runs: list[Run],
        messages: list[dict[str, Any]],
        pending: list[dict[str, Any]],
    ) -> list[ResolvedInterrupt]:
        answered: list[tuple[str, dict[str, Any], Any]] = []
        # An answer whose run wrote no checkpoint (queued, or cancelled first)
        # answers nothing; the next answer replies to the run before it.
        paused = runs[0]
        for resumed in runs[1:]:
            if not await self.branch_runs.landed(resumed):
                continue
            if command := run_kwargs(resumed).get("command"):
                run_id = str(paused["run_id"])
                snapshot = await self.history.last_checkpoint(run_id, channels=())
                answered.extend((run_id, i, command) for i in interrupts_of(snapshot))
            paused = resumed
        if not answered:
            return []
        gates = convert.unique_gates(
            [interrupt for _, interrupt, _ in answered] + pending,
            _tool_calls(messages),
        )
        out = []
        for index, (run_id, interrupt, command) in enumerate(answered):
            if gates is not None:
                call_ids = gates[index]
            else:
                # Read only now: decoding every paused run's messages is costly.
                paused_at = await self.history.last_checkpoint(run_id)
                open_calls = [
                    c for c in _tool_calls(messages_of(paused_at)) if c["status"] == "running"
                ]
                call_ids = [c["id"] for c in convert.gated_tool_calls(interrupt, open_calls)]
            out.append(ResolvedInterrupt(interrupt, command, tuple(call_ids)))
        return out


def _tool_calls(messages: list[dict[str, Any]]) -> list[ToolCallItem]:
    """The tool calls in ``messages``, ``running`` until a tool message answers."""
    _, items = convert.messages_to_items(messages, set())
    return [item for item in items if item["type"] == "tool_call"]
