"""Where each turn sits in the head's messages, and which of them are its input.

Each turn starts at its first input message in the head's messages, and ends
where the newer turn starts. An input message is found by the id it's stored
under: a client's own, or the one the worker derives from the run id. A run
the worker gave no ids (one from before it did, or a remote graph's) has its
input read from its checkpoints instead: the run's input checkpoint is saved
before the input reaches the messages channel, so the input is what the next
checkpoint added. Under exit durability, where only the run's last checkpoint
is saved, it's the first of the messages that checkpoint added that shows as the
input does, leaving out summaries. A run without input messages starts at the
first message it added.

A turn found nowhere isn't held by the head under its ids (summarized, trimmed,
forked away, or added back under new ids). On the branch, it starts where its
input step added its input when the head holds the input there as sent (a node
that adds every message back under new ids keeps their order), and otherwise
reads the messages its own last checkpoint added. An input that repeats
messages the thread already holds (a client that resends the conversation)
matches an older turn's input too; the older turn's last checkpoint then says
where the newer turn starts.

The head's messages before the thread's first turn belong to no run: a state
update wrote them, or the first run's input resent them from another
conversation (everything up to its last non-human message).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from server.api.transcript import convert
from server.api.transcript.history import config_checkpoint_id, messages_of
from server.api.transcript.runs import (
    input_messages,
    is_queued,
    resent_count,
    sent_messages,
    starts_turn,
    turn_id,
)

if TYPE_CHECKING:
    from langgraph.types import StateSnapshot

    from server.api.schema import Run
    from server.api.transcript.codec import Resume
    from server.api.transcript.history import ThreadHistory


PREFETCH_CONCURRENCY = 8


class FullWalk(Exception):
    """A resumed page that needs the walk from the newest run."""


@dataclass
class _Span:
    """Where a turn sits in the head's messages."""

    # Head message indexes [start, end), or None when the head lacks the turn.
    start: int | None = None
    end: int | None = None
    # The ids its input messages are stored under, in input order.
    input_ids: list[str] = field(default_factory=list)
    # Head messages in [start, end) that an older turn left there unchanged.
    hidden: set[str] = field(default_factory=set)
    # Input messages resent from another conversation, for the first turn.
    resent: set[str] = field(default_factory=set)


class Placement:
    """Places a page's turns in the head's messages, newest first. A turn's
    place is final once the page's walk is over: an older turn can move a
    newer one's start."""

    def __init__(
        self,
        history: ThreadHistory,
        head: StateSnapshot,
        *,
        prefetch: int = 0,
    ) -> None:
        self.history = history
        self._prefetch_left = prefetch if history.reads_concurrently else 0
        self._prefetched: set[str] = set()
        self._reads = asyncio.Semaphore(PREFETCH_CONCURRENCY)
        # Prefetched reads that hold one of the ``_reads`` slots.
        self._reading: set[str] = set()
        self.head_messages = messages_of(head)
        self._index_of = {m.get("id"): i for i, m in enumerate(self.head_messages)}
        self._spans: dict[str, _Span] = {}
        # Where the next, older turn ends.
        self._end = len(self.head_messages)
        # The span of the newest turn that holds head messages.
        self._last_held: _Span | None = None
        # Stands in for an earlier page's held turn in a resumed walk.
        self._resumed_held: _Span | None = None
        self._input_steps: dict[
            str,
            asyncio.Future[tuple[StateSnapshot | None, StateSnapshot | None]],
        ] = {}

    def resume(self, resume: Resume) -> None:
        """Continue where the page before stopped. When the head no longer
        holds the messages around that point (an edit, or a summary), the page
        takes the walk from the newest run."""
        end = 0
        if resume.last_before is not None:
            index = self._index_of.get(resume.last_before)
            if index is None:
                raise FullWalk
            end = index + 1
        if resume.first_after is not None and (
            end >= len(self.head_messages)
            or self.head_messages[end].get("id") != resume.first_after
        ):
            raise FullWalk
        self._end = end
        if resume.held:
            self._last_held = self._resumed_held = _Span(start=end)

    def resume_point(self) -> tuple[str | None, str | None, bool] | None:
        """The head messages on either side of where the next, older turn ends,
        and whether a placed turn holds head messages; None when the next page
        can't continue from here."""
        held = self._last_held
        if held is not None and held.start != self._end:
            return None
        ids = [m.get("id") for m in self.head_messages]
        last_before = ids[self._end - 1] if self._end > 0 else None
        first_after = ids[self._end] if self._end < len(ids) else None
        if (self._end > 0 and not isinstance(last_before, str)) or (
            self._end < len(ids) and not isinstance(first_after, str)
        ):
            return None
        return last_before, first_after, held is not None

    async def locate(self, runs: list[Run]) -> _Span:
        """Where a turn's ids put it in the head; its ``start`` is None when
        the head lacks it."""
        span = _Span(input_ids=await self._input_ids(runs[0]))
        placed_by = span.input_ids or await self._added_ids(runs[0])
        found = [self._index_of[i] for i in placed_by if i in self._index_of]
        if self._last_held is not None and any(i >= self._end for i in found):
            # Moving the start of a turn an earlier page sent takes its walk.
            if self._last_held is self._resumed_held:
                raise FullWalk
            self._end = await self._start_after(self._last_held, runs)
        span.end = self._end
        span.start = next((i for i in found if i < self._end), None)
        return span

    async def locate_sent(self, runs: list[Run], span: _Span) -> None:
        """Where a turn on the branch starts when the head holds none of its
        ids (a node added every message back under new ids): where its run's
        input step appended the input, when the head holds it there as sent.
        Input messages that update ones already in state (a resent
        conversation) aren't appended, so they're left out."""
        sent = input_messages(runs[0])
        if not sent:
            return
        before, after = await self.input_step(runs[0])
        held_before = messages_of(before)
        seen = {m.get("id") for m in held_before}
        appended = [convert.shown(m) for m in sent if m.get("id") not in seen]
        start = len(held_before)
        held = self.head_messages[start : start + len(appended)]
        if (
            after is None
            or not appended
            or start + len(appended) > self._end
            or any(convert.is_summary(m) for m in held)
            or [convert.shown(m) for m in held] != appended
        ):
            return
        span.input_ids = [str(m.get("id")) for m in held]
        span.start = start

    def hold(self, runs: list[Run], span: _Span) -> None:
        """Keep a turn at ``span``: the next, older turn ends where it starts."""
        self._spans[turn_id(runs)] = span
        if span.start is not None:
            self._end = span.start
            self._last_held = span

    def messages(self, runs: list[Run]) -> list[dict[str, Any]] | None:
        """A placed turn's messages in the head, or None when the head lacks it."""
        span = self._spans[turn_id(runs)]
        if span.start is None:
            return None
        return [
            m for m in self.head_messages[span.start : span.end] if m.get("id") not in span.hidden
        ]

    def input_ids(self, runs: list[Run]) -> frozenset[str]:
        """The ids of a placed turn's input messages."""
        span = self._spans[turn_id(runs)]
        return frozenset(span.input_ids) - span.resent

    def start_after_resent(self, first: list[Run]) -> None:
        """Start the thread's first turn after the messages its input resent
        from another conversation: the ones up to its last non-human one."""
        span = self._spans[turn_id(first)]
        if span.start is None:
            return
        split = resent_count(input_messages(first[0]))
        if split == 0:
            return
        starts = [self._index_of[i] for i in span.input_ids[split:] if i in self._index_of]
        if not starts:
            return
        span.start = min(starts)
        span.resent = set(span.input_ids[:split])

    def before_first(self, first: list[Run] | None) -> list[dict[str, Any]]:
        """The head's messages before the thread's first turn, once the walk
        has placed it. A first turn the head lacks has its messages read from
        its checkpoints, so none are counted before it unless it's queued."""
        if (
            first is not None
            and self._spans[turn_id(first)].start is None
            and not is_queued(first[-1])
        ):
            return []
        held = self._last_held
        end = held.start if held is not None else len(self.head_messages)
        return [m for m in self.head_messages[:end] if not convert.is_summary(m)]

    async def input_step(
        self,
        run: Run,
    ) -> tuple[StateSnapshot | None, StateSnapshot | None]:
        """The state before the run's input, and the first state that holds it.

        Under exit durability the run saved only its last checkpoint, whose
        parent is the state before it.
        """
        run_id = str(run["run_id"])
        step = self._input_steps.get(run_id)
        # The walk needs this one now, so it doesn't wait for a slot behind
        # reads for turns it may never place.
        if step is None or step.cancelled() or (not step.done() and run_id not in self._reading):
            if step is not None:
                step.cancel()
            step = asyncio.ensure_future(self._read_input_step(run_id))
            self._input_steps[run_id] = step
        return await step

    def prefetch(self, runs: list[Run]) -> None:
        """Start reading the input steps that a batch of runs' turns will need
        (inputs the head doesn't hold under their ids), so a page reads them
        at once rather than one turn at a time."""
        for run in runs:
            if self._prefetch_left <= 0:
                return
            if not starts_turn(run) or is_queued(run):
                continue
            run_id = str(run["run_id"])
            self._prefetch_left -= 1
            self._prefetched.add(run_id)
            if not self._holds_input(run) and run_id not in self._input_steps:
                self._input_steps[run_id] = asyncio.ensure_future(
                    self._prefetch_input_step(run_id),
                )

    def skip(self, run: Run) -> None:
        """Stop reading the input step of a run off the head's branch, and
        let the next batch prefetch a turn in its place."""
        run_id = str(run["run_id"])
        if run_id in self._prefetched:
            self._prefetched.discard(run_id)
            self._prefetch_left += 1
        step = self._input_steps.get(run_id)
        if step is not None and not step.done():
            step.cancel()

    async def close(self) -> None:
        """Stop the reads ``prefetch`` started that no turn awaited."""
        steps = list(self._input_steps.values())
        for step in steps:
            step.cancel()
        await asyncio.gather(*steps, return_exceptions=True)

    def _holds_input(self, run: Run) -> bool:
        """Whether the head holds every input message of a run under the id
        ``_input_ids`` looks for first."""
        sent = sent_messages(run)
        return bool(sent) and all(
            self._stored_id(message, sent_id) in self._index_of for message, sent_id in sent
        )

    async def input_delivered(self, run: Run) -> bool:
        """Whether a run's input reached the thread's state. Its input
        checkpoint holds the input only in ``__start__``; the next checkpoint
        puts it in the channels."""
        _, after = await self.input_step(run)
        return after is not None

    async def _prefetch_input_step(
        self,
        run_id: str,
    ) -> tuple[StateSnapshot | None, StateSnapshot | None]:
        async with self._reads:
            self._reading.add(run_id)
            try:
                return await self._read_input_step(run_id)
            finally:
                self._reading.discard(run_id)

    async def _read_input_step(
        self,
        run_id: str,
    ) -> tuple[StateSnapshot | None, StateSnapshot | None]:
        started = await self.history.last_checkpoint(run_id, source="input")
        if started is not None:
            step = (started.metadata or {}).get("step")
            if not isinstance(step, int):
                return started, None
            return started, await self.history.last_checkpoint(run_id, step=step + 1)
        last = await self.history.last_checkpoint(run_id)
        parent = config_checkpoint_id(last.parent_config) if last is not None else None
        return (await self.history.state(parent) if parent else None), last

    async def _input_ids(self, run: Run) -> list[str]:
        """The ids the run's input messages are stored under, in input order.

        A message the worker gave no id (its derived id isn't in the head) takes
        the id of a message the run's input step added that isn't another
        input's own or a summary: the first that shows as it does, else the
        first left. Under exit durability that step also holds what the run's
        nodes added, such as a summary written before the model call.
        """
        sent = sent_messages(run)
        ids = [self._stored_id(message, sent_id) for message, sent_id in sent]
        if is_queued(run) or all(i in self._index_of for i in ids):
            return ids
        before, after = await self.input_step(run)
        if after is None:
            return ids
        own = [
            sent_id is not None and i == str(sent_id)
            for i, (_, sent_id) in zip(ids, sent, strict=True)
        ]
        own_ids = {i for i, is_own in zip(ids, own, strict=True) if is_own}
        added = _added_by_step(before, after, skip=own_ids)
        return _match_stored_ids(ids, own, [message for message, _ in sent], added)

    def _stored_id(self, message: dict[str, Any], sent_id: Any) -> str:
        """The id an input message is stored under: the worker's, except that
        reducers the worker doesn't give ids to keep an empty id as sent."""
        if sent_id == "" and "" in self._index_of and message["id"] not in self._index_of:
            return ""
        return str(message["id"])

    async def _added_ids(self, run: Run) -> list[str]:
        """The ids of the messages a run without input messages added."""
        if is_queued(run):
            return []
        before, _ = await self.input_step(run)
        end = await self.history.last_checkpoint(str(run["run_id"]))
        seen = {m.get("id") for m in messages_of(before)}
        return [str(m.get("id")) for m in messages_of(end) if m.get("id") not in seen]

    async def _start_after(self, held: _Span, older: list[Run]) -> int:
        """Move ``held``'s start past the messages the ``older`` turn left in
        state, and return where the older turn's messages in the head end.

        When ``held``'s input replaced one of those messages, ``held`` keeps its
        start and hides the ones left unchanged, and the older turn reads its
        messages from its checkpoints.
        """
        snapshot = await self.history.last_checkpoint(str(older[-1]["run_id"]))
        before = {m.get("id"): convert.shown(m) for m in messages_of(snapshot)}
        first = held.start or 0
        start = len(self.head_messages) if held.end is None else held.end
        while start > first and self.head_messages[start - 1].get("id") not in before:
            start -= 1
        left = [m for m in self.head_messages[first:start] if m.get("id") in before]
        if any(before[m.get("id")] != convert.shown(m) for m in left):
            held.hidden |= {m.get("id") for m in left if before[m.get("id")] == convert.shown(m)}
            return first
        held.start = start
        return start


def _added_by_step(
    before: StateSnapshot | None,
    after: StateSnapshot | None,
    *,
    skip: set[str],
) -> list[dict[str, Any]]:
    """The messages a run's input step added, other than ``skip`` and summaries."""
    seen = {m.get("id") for m in messages_of(before)}
    return [
        m
        for m in messages_of(after)
        if m.get("id") not in seen and str(m.get("id")) not in skip and not convert.is_summary(m)
    ]


def _match_stored_ids(
    ids: list[str],
    own: list[bool],
    sent: list[dict[str, Any]],
    added: list[dict[str, Any]],
) -> list[str]:
    """Each input's stored id. An input sent without an id of its own takes the
    id of a message in ``added``: the first that shows as it does, else the
    first left."""
    left = list(added)
    out = []
    for i, is_own, message in zip(ids, own, sent, strict=True):
        taken = None
        if not is_own and left:
            shown = convert.shown(message)
            taken = next((m for m in left if convert.shown(m) == shown), left[0])
            left.remove(taken)
        out.append(i if taken is None else str(taken.get("id")))
    return out
