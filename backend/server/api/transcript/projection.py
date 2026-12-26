"""Project a thread stream's relayed events onto ``turn``, ``item`` and ``delta``.

A projection holds one reader's view of the turns, starting from the page it's
seeded with, and runs over the thread's buffered events and then its live ones.
``messages-tuple`` chunks become deltas with a server-assigned block index and
an offset in UTF-16 units; ``updates`` carry the message each node stored, which
replaces the item built from chunks, and interrupts. When a run ends, the reader
hands it the turn as ``/transcript`` builds it, so the stream ends where the
page does. It reads nothing itself: whether an event still fits the view is the
branch guard's call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from langchain_core.utils.utils import LC_ID_PREFIX
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from server.api.transcript import convert, records
from server.api.transcript.events import (
    Cancelled,
    Chunk,
    Custom,
    Event,
    Refused,
    RunError,
    RunStarted,
    Updates,
)
from server.api.transcript.runs import (
    input_messages,
    resent_count,
    run_kwargs,
    starts_turn,
)
from server.api.transcript.status import TurnMove, transition

if TYPE_CHECKING:
    from server.api.schema import Run


class Emitted(NamedTuple):
    event: str
    data: dict[str, Any]
    # Whether it gets a position: stored changes and custom events do.
    positioned: bool


_I = TypeVar("_I", bound=records.Item)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass
class _Streamed:
    """A message whose chunks are arriving."""

    item_id: str
    turn_id: str
    # (part, (provider index, key in block)) -> [block position, text so far]
    blocks: dict[tuple[str, Any], list[Any]] = field(default_factory=dict)
    # tool-call chunk index -> tool call id
    calls: dict[Any, str] = field(default_factory=dict)
    args: dict[str, str] = field(default_factory=dict)


@dataclass
class Projection:
    thread_id: str
    turns: dict[str, records.TurnHeader] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    items: dict[str | None, records.Item] = field(default_factory=dict)
    item_turn: dict[str | None, str] = field(default_factory=dict)
    run_turn: dict[str, str] = field(default_factory=dict)
    streamed: dict[str, _Streamed] = field(default_factory=dict)
    # task namespace -> its latest chunk id from the provider
    unjoined: dict[str | None, str] = field(default_factory=dict)
    finished_runs: set[str] = field(default_factory=set)
    # Runs whose events are building their turn: started and not finished.
    running: set[str] = field(default_factory=set)
    # Answers strict resume refused. Their turn ends as the page shows it,
    # without them.
    refused_runs: set[str] = field(default_factory=set)

    def seed(self, turns_newest_first: list[records.Turn]) -> None:
        for turn in reversed(turns_newest_first):
            self._remember_turn(turn)
            for run_id in turn["run_ids"]:
                self.finished_runs.add(run_id)
            for item in turn["items"]:
                self._add(turn["id"], item.copy())
        for turn in turns_newest_first:
            if turn["status"] in records.ACTIVE_TURN_STATUSES:
                self.finished_runs.difference_update(turn["run_ids"])
            if turn["status"] == "running" and turn["run_ids"]:
                self.running.add(turn["run_ids"][-1])

    def _remember_turn(
        self,
        turn: records.Turn | records.TurnHeader,
    ) -> records.TurnHeader:
        record: records.TurnHeader = {
            "id": turn["id"],
            "status": turn["status"],
            "run_ids": turn["run_ids"],
            "inputs": turn["inputs"],
        }
        if turn["id"] not in self.turns:
            self.order.append(turn["id"])
        self.turns[turn["id"]] = record
        for run_id in record["run_ids"]:
            self.run_turn[run_id] = turn["id"]
        return record

    def _add(self, turn_id: str, item: _I) -> _I:
        self.items[item["id"]] = item
        self.item_turn[item["id"]] = turn_id
        return item

    def _turn_event(self, turn: records.TurnHeader) -> Emitted:
        return Emitted("turn", {"turn": dict(turn)}, True)

    def _item_event(self, item: records.Item) -> Emitted:
        return Emitted(
            "item",
            {"turn_id": self.item_turn[item["id"]], "item": dict(item)},
            True,
        )

    def _move(self, turn: records.TurnHeader, move: TurnMove) -> list[Emitted]:
        """Move a turn's status for ``move``; its record when that changes it."""
        status = transition(turn["status"], move)
        if status is None:
            return []
        turn["status"] = status
        return [self._turn_event(turn)]

    def turn_items(self, turn_id: str) -> list[records.Item]:
        return [self.items[i] for i, t in self.item_turn.items() if t == turn_id]

    def knows_run(self, run_id: str | None) -> bool:
        return run_id is not None and run_id in self.run_turn

    def is_finished(self, run_id: str | None) -> bool:
        return run_id is not None and run_id in self.finished_runs

    def finished_turn(self, run_id: str | None) -> str | None:
        if run_id is None or run_id not in self.finished_runs:
            return None
        return self.run_turn.get(run_id)

    def refused_turn(self, run_id: str) -> str | None:
        """The turn of a run whose answer strict resume refused."""
        return self.run_turn.get(run_id) if run_id in self.refused_runs else None

    def runs(self) -> list[str]:
        """Every run in the view, oldest turn first."""
        return [r for t in self.order for r in self.turns[t]["run_ids"]]

    def active_runs(self) -> list[str]:
        return [
            r
            for t in self.order
            if self.turns[t]["status"] in records.ACTIVE_TURN_STATUSES
            for r in self.turns[t]["run_ids"]
        ]

    def has_active_turn(self) -> bool:
        return any(self.turns[t]["status"] in records.ACTIVE_TURN_STATUSES for t in self.order)

    def turn_records(self, turn_id: str) -> list[Emitted]:
        """A turn's current records, as repeats without a position. The first
        run's turn brings the history turn before it, which its start sent."""
        out: list[Emitted] = []
        if self.order[:2] == [self.thread_id, turn_id]:
            out.extend(self._records(self.thread_id))
        out.extend(self._records(turn_id))
        return out

    def _records(self, turn_id: str) -> list[Emitted]:
        out = [self._item_event(i)._replace(positioned=False) for i in self.turn_items(turn_id)]
        out.append(self._turn_event(self.turns[turn_id])._replace(positioned=False))
        return out

    def active_records(self) -> list[Emitted]:
        """Current records of turns still in progress, text and args so far."""
        out: list[Emitted] = []
        for turn_id in self.order:
            if not self.is_over(turn_id):
                out.extend(self.turn_records(turn_id))
        return out

    def is_over(self, turn_id: str) -> bool:
        """Whether a turn ended: it isn't waiting, in progress or paused."""
        status = self.turns[turn_id]["status"]
        return status not in records.ACTIVE_TURN_STATUSES and status != "paused"

    def apply(self, event: Event, started: Run | None = None) -> list[Emitted]:
        """The records an event changes. ``started`` is the run it starts, if any."""
        if isinstance(event, RunStarted):
            return self._run_started(event.started, started)
        run_id = event.run_id
        if isinstance(event, Refused) and run_id is not None:
            self.refused_runs.add(run_id)
        turn_id = self.run_turn.get(run_id or "")
        if event.namespace or turn_id is None or run_id in self.finished_runs:
            return []
        data = event.data
        if isinstance(event, Custom):
            return [Emitted("custom", {"turn_id": turn_id, "data": data}, True)]
        if isinstance(event, Refused):
            return []
        if isinstance(event, RunError):
            return self._run_failed(turn_id, cancelled=isinstance(event, Cancelled))
        if isinstance(event, Chunk) and isinstance(data, list) and data:
            metadata = data[1] if len(data) > 1 and isinstance(data[1], dict) else {}
            return self._message(
                turn_id,
                convert.as_dict(data[0]),
                metadata.get("langgraph_checkpoint_ns"),
            )
        if isinstance(event, Updates) and isinstance(data, dict):
            return self._updates(turn_id, data)
        return []

    def _run_started(self, run_id: str, run: Run | None) -> list[Emitted]:
        if run_id in self.run_turn:
            return self._run_restarted(run_id, run)
        self.running.add(run_id)
        kwargs = run_kwargs(run) if run is not None else {}
        newest = self.turns[self.order[-1]] if self.order else None
        # A turn without runs holds the messages from before the first run.
        if (run is None or not starts_turn(run)) and newest and newest["run_ids"]:
            turn = newest
            turn["run_ids"].append(run_id)
            self.run_turn[run_id] = turn["id"]
            out = self._move(turn, "run_joined")
            out.extend(self._resolve_interrupts(turn["id"], kwargs.get("command")))
            return out
        sent = input_messages(run) if run is not None else []
        resent = resent_count(sent)
        out = self._history(sent[:resent]) if not self.order else []
        inputs = [
            convert.input_item(message, "delivered")
            for message in sent[resent:]
            if convert.message_type(message) == "human"
        ]
        turn = self._remember_turn(
            {"id": run_id, "status": "running", "run_ids": [run_id], "inputs": inputs},
        )
        out.append(self._turn_event(turn))
        return out

    def _run_restarted(self, run_id: str, run: Run | None) -> list[Emitted]:
        """A seeded run's start: a queued turn starts running, and when it's
        its turn's latest run, an earlier run's replayed failure doesn't end
        the turn. An answer that waited in the queue resolves its interrupt,
        given ``run``, even when a later answer waits behind it."""
        turn = self.turns[self.run_turn[run_id]]
        if run_id in self.finished_runs:
            return []
        self.running.add(run_id)
        delivered = turn["run_ids"][0] == run_id and self._deliver_inputs(turn)
        out = []
        if turn["run_ids"][-1] == run_id:
            out.extend(self._move(turn, "run_restarted"))
        if delivered and not out:
            out.append(self._turn_event(turn))
        if run is not None and turn["run_ids"][0] != run_id:
            out.extend(
                self._resolve_interrupts(turn["id"], run_kwargs(run).get("command")),
            )
        return out

    def _deliver_inputs(self, turn: records.TurnHeader) -> bool:
        """Mark a queued turn's inputs delivered as its run starts; whether
        any were queued."""
        queued = [i for i in turn["inputs"] if i["status"] == "queued"]
        for item in queued:
            item["status"] = "delivered"
        return bool(queued)

    def answers_pending(self, run_id: str) -> bool:
        """Whether a seeded run is an answer to an interrupt its turn still
        shows pending."""
        turn_id = self.run_turn.get(run_id)
        if turn_id is None or self.turns[turn_id]["run_ids"][0] == run_id:
            return False
        return any(
            i["type"] == "interrupt" and i["status"] == "pending" for i in self.turn_items(turn_id)
        )

    def _history(self, messages: list[dict[str, Any]]) -> list[Emitted]:
        """The turn of the messages a thread's first run resent, which no run
        on the thread said."""
        if not messages:
            return []
        history = convert.history_turn(self.thread_id, messages)
        turn = self._remember_turn(history)
        out = [self._item_event(self._add(turn["id"], item)) for item in history["items"]]
        out.append(self._turn_event(turn))
        return out

    def left_behind(self, run_id: str, run: Run | None) -> tuple[str, bool] | None:
        """The turn before the new turn a run's start opens, and whether the
        view has it paused. A seeded run that hadn't started leaves the turn
        before it paused on the page; one that had leaves it closed, though a
        client from before the start may still hold it paused."""
        turn_id = self.run_turn.get(run_id)
        if turn_id is None:
            if run is None or not starts_turn(run):
                return None
            newest = self._ran_before(len(self.order))
            if newest is None or newest["status"] != "paused":
                return None
            return newest["id"], True
        index = self.order.index(turn_id)
        if self.turns[turn_id]["run_ids"][0] != run_id:
            return None
        before = self._ran_before(index)
        if (
            before is None
            or not before["run_ids"]
            or before["status"] in records.ACTIVE_TURN_STATUSES
        ):
            return None
        return before["id"], before["status"] == "paused"

    def _ran_before(self, index: int) -> records.TurnHeader | None:
        """The newest turn before ``index`` in ``order``, past the turns of
        delayed runs cancelled before they started, which hold nothing."""
        for turn_id in reversed(self.order[:index]):
            turn = self.turns[turn_id]
            if turn["status"] != "cancelled" or self.turn_items(turn_id):
                return turn
        return None

    def unanswered(
        self,
        turn_id: str,
        interrupts: list[dict[str, Any]],
        status: records.TurnStatus | None,
    ) -> list[Emitted]:
        """A new turn leaves a paused turn's interrupts unanswered. The page
        shows that turn without them, its calls that have no result
        incomplete, and its last run's ``status``.

        ``interrupts`` are the ones the turn was paused on, for a view that
        has the page's turn rather than the paused one a client may hold.
        """
        if status is None and not interrupts:
            return []
        calls = [
            i
            for i in self.turn_items(turn_id)
            if i["type"] == "tool_call"
            and i["status"] in ("running", "awaiting_approval", "incomplete")
        ]
        for interrupt in interrupts:
            if interrupt.get("id") and interrupt["id"] not in self.items:
                gated = convert.gated_tool_calls(interrupt, calls)
                item, _ = convert.pending_interrupt(
                    interrupt,
                    [call.copy() for call in gated],
                )
                self._add(turn_id, item)
        dropped = [
            i
            for i in self.turn_items(turn_id)
            if i["type"] == "interrupt" and i["status"] == "pending"
        ]
        convert.end_open_tool_calls(calls)
        out = [self._item_event(call) for call in calls]
        for item in dropped:
            item["status"] = "discarded"
            out.append(self._item_event(item))
        turn = self.turns[turn_id]
        if status is not None:
            turn["status"] = status
        out.append(self._turn_event(turn))
        return out

    def _resolve_interrupts(self, turn_id: str, command: Any) -> list[Emitted]:
        out = []
        for item in self.turn_items(turn_id):
            if item["type"] != "interrupt" or item["status"] != "pending":
                continue
            calls = [i for i in self.items.values() if i["type"] == "tool_call"]
            released = convert.resolve_interrupt(item, command, calls)
            out.append(self._item_event(item))
            out.extend(self._item_event(call) for call in released)
        return out

    def _run_failed(self, turn_id: str, *, cancelled: bool) -> list[Emitted]:
        out: list[Emitted] = []
        for item in self.turn_items(turn_id):
            if item["type"] != "interrupt" and item["status"] == "in_progress":
                item["status"] = "incomplete"
                out.append(self._item_event(item))
        if not cancelled:
            out.extend(self._move(self.turns[turn_id], "run_failed"))
        return out

    def mark_finished(self, run_id: str) -> None:
        """Note a run's end that the client already has."""
        self.finished_runs.add(run_id)
        self.running.discard(run_id)

    def run_finished(self, run_id: str, stored: records.Turn | None) -> list[Emitted]:
        """Close a run's turn and replace it with ``stored``, its ``/transcript`` turn."""
        self.mark_finished(run_id)
        turn_id = self.run_turn.get(run_id)
        if turn_id is None:
            # A run the seed missed: its stored turn is all there is.
            if stored is None:
                return []
            turn_id = stored["id"]
            for rid in stored["run_ids"]:
                self.run_turn[rid] = turn_id
        if stored is not None:
            return self._take(turn_id, stored, interrupts=False)
        out: list[Emitted] = []
        for item in self.turn_items(turn_id):
            if item["type"] != "interrupt" and item["status"] == "in_progress":
                item["status"] = "incomplete"
                out.append(self._item_event(item))
        return out

    def take_page(self, page_turns: list[records.Turn], run_id: str) -> list[Emitted]:
        """Bring the turns a run's queue change touched up to the page: its
        turn on the page and in the view, and the turns a delayed run moved
        between (it sits at its due time until it starts). Turns with a
        streaming run are left to their events."""
        touched = {self.run_turn.get(run_id)}
        for stored in page_turns:
            for rid in stored["run_ids"]:
                was = self.run_turn.get(rid)
                if rid == run_id or (was is not None and was != stored["id"]):
                    touched.update((stored["id"], was))
        out: list[Emitted] = []
        for stored in reversed(page_turns):
            if stored["id"] not in touched:
                continue
            current = self.turns.get(stored["id"])
            runs = {*stored["run_ids"], *(current["run_ids"] if current else [])}
            if stored["status"] == "running" or runs & self.running:
                continue
            if stored["status"] not in records.ACTIVE_TURN_STATUSES:
                self.finished_runs.update(stored["run_ids"])
            if current is None or not self._shows(stored):
                out.extend(self._take(stored["id"], stored, interrupts=True))
        self._order_as(page_turns)
        return out

    def _order_as(self, page_turns: list[records.Turn]) -> None:
        """Put the view's turns in the page's order. The page orders delayed
        runs by when they're due, and the turn before a starting run is the
        one it leaves behind."""
        on_page = list(
            dict.fromkeys(t["id"] for t in reversed(page_turns) if t["id"] in self.turns),
        )
        placed = set(on_page)
        slots = [i for i, turn_id in enumerate(self.order) if turn_id in placed]
        for slot, turn_id in zip(slots, on_page, strict=True):
            self.order[slot] = turn_id

    def ended_turns(self) -> list[str]:
        return [t for t in self.order if self.is_over(t)]

    def _shows(self, stored: records.Turn) -> bool:
        """Whether the view's turn is ``stored``, discarded items aside."""
        shown = [i for i in self.turn_items(stored["id"]) if i["status"] != "discarded"]
        current = self.turns[stored["id"]]
        return shown == stored["items"] and all(
            current[k] == stored[k] for k in ("status", "run_ids", "inputs")
        )

    def _take(
        self,
        turn_id: str,
        stored: records.Turn,
        *,
        interrupts: bool,
    ) -> list[Emitted]:
        """Replace a turn with ``stored``, its ``/transcript`` turn. What the
        page lacks, such as a failed run's cut-off text or a regenerated answer,
        is discarded, and with ``interrupts``, so is an interrupt it lacks."""
        out: list[Emitted] = []
        kept = {i["id"] for i in stored["items"]}
        for item in self.turn_items(turn_id):
            if (
                item["id"] in kept
                or item["status"] == "discarded"
                or (item["type"] == "interrupt" and not interrupts)
            ):
                continue
            item["status"] = "discarded"
            out.append(self._item_event(item))
        record = self._remember_turn(stored)
        for item in stored["items"]:
            if self.items.get(item["id"]) != item:
                out.append(self._item_event(self._add(turn_id, item.copy())))
        out.append(self._turn_event(record))
        return out

    def _message(
        self,
        turn_id: str,
        chunk: dict[str, Any],
        task: str | None,
    ) -> list[Emitted]:
        kind = convert.message_type(chunk)
        if kind != "ai":
            return self._stored(turn_id, chunk)
        if not chunk.get("id"):
            return []
        if chunk.get("type") == "ai":
            # A whole message a node returned without streaming it.
            return self._stored(turn_id, chunk)
        return self._chunk(turn_id, chunk, task)

    def _streamed_for(self, turn_id: str, chunk_id: str, task: str | None) -> _Streamed:
        """The message a chunk belongs to. The OpenAI Responses API puts its id,
        which the stored message keeps, on a first empty chunk only; LangChain
        gives the rest their model run's id."""
        streamed = self.streamed.get(chunk_id)
        if streamed is not None:
            return streamed
        if chunk_id.startswith(LC_ID_PREFIX):
            opened = self.streamed.get(self.unjoined.pop(task, ""))
            if opened is not None and not opened.blocks and not opened.calls:
                streamed = opened
        else:
            self.unjoined[task] = chunk_id
        if streamed is None:
            streamed = _Streamed(chunk_id, turn_id)
        self.streamed[chunk_id] = streamed
        return streamed

    def _chunk(
        self,
        turn_id: str,
        chunk: dict[str, Any],
        task: str | None,
    ) -> list[Emitted]:
        streamed = self._streamed_for(turn_id, chunk["id"], task)
        existing = self.items.get(streamed.item_id)
        if existing is not None and (
            existing["type"] != "message" or existing["status"] != "in_progress"
        ):
            return []
        return [
            *self._text_deltas(turn_id, streamed, chunk, existing),
            *self._arg_deltas(turn_id, streamed, chunk),
        ]

    def _text_deltas(
        self,
        turn_id: str,
        streamed: _Streamed,
        chunk: dict[str, Any],
        message: records.MessageItem | None,
    ) -> list[Emitted]:
        """A chunk's text and reasoning as deltas, opening the message's item
        on its first piece."""
        out: list[Emitted] = []
        for part, text, provider_index in _pieces(chunk):
            if message is None:
                message = self._add(
                    turn_id,
                    convert.message_item(
                        {**chunk, "id": streamed.item_id, "content": ""},
                        "in_progress",
                    ),
                )
                out.append(self._item_event(message))
            key = (part, provider_index)
            if key not in streamed.blocks:
                streamed.blocks[key] = [len(streamed.blocks), ""]
                message["content"].append({"type": part, "text": ""})
            position, so_far = streamed.blocks[key]
            out.append(_delta(turn_id, streamed.item_id, part, position, so_far, text))
            streamed.blocks[key][1] = so_far + text
            message["content"][position]["text"] = so_far + text
        return out

    def _arg_deltas(
        self,
        turn_id: str,
        streamed: _Streamed,
        chunk: dict[str, Any],
    ) -> list[Emitted]:
        """A chunk's tool-call arguments as deltas, opening each call's item on
        its first chunk."""
        out: list[Emitted] = []
        for call_chunk in chunk.get("tool_call_chunks") or []:
            index = call_chunk.get("index")
            if call_chunk.get("id") and index not in streamed.calls:
                streamed.calls[index] = call_chunk["id"]
                streamed.args[call_chunk["id"]] = ""
                if call_chunk["id"] not in self.items:
                    item = convert.tool_call_item(
                        {
                            "id": call_chunk["id"],
                            "name": call_chunk.get("name"),
                            "args": "",
                        },
                        "in_progress",
                    )
                    out.append(self._item_event(self._add(turn_id, item)))
            call_id = streamed.calls.get(index)
            args = call_chunk.get("args") or ""
            if call_id is None or not args:
                continue
            out.append(
                _delta(turn_id, call_id, "args", 0, streamed.args[call_id], args),
            )
            streamed.args[call_id] += args
            call = self.items.get(call_id)
            if call is not None and call["type"] == "tool_call" and call["status"] == "in_progress":
                call["args"] = streamed.args[call_id]
        return out

    def _updates(self, turn_id: str, data: dict[str, Any]) -> list[Emitted]:
        out: list[Emitted] = []
        for node, value in data.items():
            if node == "__interrupt__":
                out.extend(self._interrupts(turn_id, value))
                continue
            messages = value.get("messages") if isinstance(value, dict) else None
            if messages is None:
                continue
            written = [
                convert.as_dict(message)
                for message in (messages if isinstance(messages, list) else [messages])
            ]
            if any(
                convert.message_type(m) == "remove" and m.get("id") == REMOVE_ALL_MESSAGES
                for m in written
            ):
                # A rewrite of the whole list, as summarization makes, restates
                # earlier turns' messages, including ones older than the seed.
                continue
            for message in written:
                out.extend(self._stored(turn_id, message))
        return out

    def _stored(self, turn_id: str, message: dict[str, Any]) -> list[Emitted]:
        owner = self.item_turn.get(message.get("id") or "")
        if owner is not None and owner != turn_id:
            # Middleware can send an earlier turn's messages again.
            return []
        kind = convert.message_type(message)
        out: list[Emitted] = []
        if kind == "ai":
            if convert.content_blocks(message) or (message.get("id") in self.items):
                item = convert.message_item(message, "completed")
                if item != self.items.get(item["id"]):
                    out.append(self._item_event(self._add(turn_id, item)))
            for call in message.get("tool_calls") or []:
                current = self.items.get(call["id"])
                if current is not None and current["status"] not in (
                    "in_progress",
                    "running",
                ):
                    continue
                item = convert.tool_call_item(call, "running")
                if item != current:
                    out.append(self._item_event(self._add(turn_id, item)))
        elif kind == "tool":
            item = self.items.get(message.get("tool_call_id") or "")
            if (
                item is not None
                and item["type"] == "tool_call"
                and item["status"]
                in (
                    "in_progress",
                    "running",
                    "awaiting_approval",
                )
            ):
                convert.complete_tool_call(item, message)
                out.append(self._item_event(item))
        elif self._added_mid_turn(kind, message):
            item = convert.message_item(message, "completed")
            if item != self.items.get(item["id"]):
                out.append(self._item_event(self._add(turn_id, item)))
        return out

    def _added_mid_turn(self, kind: str, message: dict[str, Any]) -> bool:
        message_id = message.get("id")
        return (
            bool(message_id)
            and kind != "remove"
            and not convert.is_summary(message)
            and not any(i["id"] == message_id for t in self.turns.values() for i in t["inputs"])
        )

    def _interrupts(self, turn_id: str, value: Any) -> list[Emitted]:
        out: list[Emitted] = []
        for interrupt in value if isinstance(value, list) else [value]:
            interrupt = convert.as_dict(interrupt)
            if not interrupt.get("id") or interrupt["id"] in self.items:
                continue
            open_calls = [i for i in self.turn_items(turn_id) if i["type"] == "tool_call"]
            item, held = convert.pending_interrupt(
                interrupt,
                convert.gated_tool_calls(interrupt, open_calls),
            )
            out.extend(self._item_event(call) for call in held)
            out.append(self._item_event(self._add(turn_id, item)))
        if out:
            out.extend(self._move(self.turns[turn_id], "interrupted"))
        return out


def _delta(
    turn_id: str,
    item_id: str,
    part: str,
    index: int,
    so_far: str,
    text: str,
) -> Emitted:
    """``text`` appended to part ``index`` of an item after ``so_far``. Clients
    trim what they have by its offset, so a delta gets no position."""
    return Emitted(
        "delta",
        {
            "turn_id": turn_id,
            "item_id": item_id,
            "part": part,
            "index": index,
            "offset": utf16_len(so_far),
            "text": text,
        },
        False,
    )


def _pieces(chunk: dict[str, Any]) -> list[tuple[convert.TextKind, str, Any]]:
    """A chunk's text and reasoning, each keyed by its block's index, which
    langchain-core gives each part of a split block."""
    return [
        (*text, block.get("index"))
        for block in convert.standard_blocks(chunk)
        if (text := convert.text_of(block)) is not None and text[1]
    ]
