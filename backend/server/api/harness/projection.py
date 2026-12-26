"""Projects a harness program's events into thread values and stream events.

The program speaks the runner protocol (``deployment-runtime/PROTOCOL.md``).
This module turns its events into the thread's ``{"messages": [...]}`` values,
its pending interrupts, and the Agent Server stream events clients read:
``messages`` (``[AIMessageChunk, metadata]`` tuples), ``messages/complete``,
``updates``, ``values``, ``tools`` and ``custom``. It does no I/O.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

# The node a harness thread's messages come from, in updates and metadata.
NODE = "agent"


@dataclass(frozen=True, slots=True)
class Out:
    """One stream event, published as ``mode``."""

    mode: str
    payload: Any


@dataclass(slots=True)
class _Block:
    kind: str  # "text", "reasoning" or "tool_call"
    index: int
    call_index: int | None = None
    text: str = ""
    id: str | None = None
    name: str | None = None
    sent_id: bool = False
    sent_name: bool = False


@dataclass(slots=True)
class _Live:
    """A message whose deltas are streaming, and what they added up to."""

    blocks: list[_Block] = field(default_factory=list)

    def block(self, kind: str, call_index: int | None = None) -> _Block:
        if kind == "tool_call":
            for b in self.blocks:
                if b.kind == "tool_call" and b.call_index == call_index:
                    return b
        elif self.blocks and self.blocks[-1].kind == kind:
            return self.blocks[-1]
        b = _Block(kind=kind, index=len(self.blocks), call_index=call_index)
        self.blocks.append(b)
        return b

    def text(self, kind: str) -> str:
        return "".join(b.text for b in self.blocks if b.kind == kind)


def interrupt_from_pending(p: dict[str, Any]) -> dict[str, Any]:
    """An interrupt as stored on the thread, from a journal's pending interrupt."""
    return {
        "id": p["interrupt_id"],
        "value": {
            "type": "tool_approval",
            "tool": p.get("tool"),
            "args": p.get("args"),
            "tool_call_id": p.get("tool_call_id"),
        },
    }


def _ai_content(text: str, reasoning: str) -> Any:
    if not reasoning:
        return text
    content: list[dict[str, Any]] = [{"type": "reasoning", "reasoning": reasoning}]
    if text:
        content.append({"type": "text", "text": text})
    return content


class Projection:
    """A thread's values and pending interrupts, kept up to date from its events."""

    def __init__(
        self,
        thread_id: str,
        values: dict[str, Any] | None = None,
        interrupts: list[dict[str, Any]] | None = None,
    ) -> None:
        self.thread_id = thread_id
        values = dict(values or {})
        self.messages: list[dict[str, Any]] = list(values.pop("messages", None) or [])
        self.extra = values
        self.interrupts: list[dict[str, Any]] = list(interrupts or [])
        self.run_id: str | None = None
        self._live: dict[str, _Live] = {}
        self._tool_names: dict[str, str] = {}

    def values(self) -> dict[str, Any]:
        """The thread's values, with the messages being streamed as far as they got."""
        messages = list(self.messages)
        for mid, live in self._live.items():
            self._upsert(messages, self._partial(mid, live, None))
        return {**self.extra, "messages": messages}

    def checkpoint(self) -> dict[str, Any]:
        """The checkpoint payload Threads.set_status takes."""
        return {
            "values": self.values(),
            "next": [NODE] if self.interrupts else [],
            "tasks": [{"id": self.run_id or NODE, "interrupts": self.interrupts}]
            if self.interrupts
            else [],
        }

    def add_input(self, messages: list[dict[str, Any]]) -> list[Out]:
        for m in messages:
            self._upsert(self.messages, m)
        return [
            Out("updates", {"input": {"messages": messages}}),
            Out("values", self.values()),
        ]

    def apply(self, event: dict[str, Any]) -> list[Out]:
        """Apply one program event, and return the stream events it makes."""
        handler = getattr(self, "_on_" + event["type"].replace(".", "_"), None)
        return handler(event) if handler is not None else []

    def end_turn(self, status: str, reason: str | None = None) -> list[Out]:
        """End the running turn: messages it left streaming are kept, marked interrupted."""
        out: list[Out] = []
        if status not in ("done", "paused"):
            for mid, live in list(self._live.items()):
                out += self._emit(
                    self._partial(mid, live, reason or status),
                    streamed=True,
                )
        self._live.clear()
        return out

    def _meta(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "langgraph_node": NODE,
            "run_id": self.run_id,
        }

    def _chunk(self, mid: str, block: dict[str, Any]) -> Out:
        chunk: dict[str, Any] = {
            "type": "AIMessageChunk",
            "id": mid,
            "content": [block],
        }
        if block["type"] == "tool_call_chunk":
            chunk["tool_call_chunks"] = [block]
        return Out("messages", [chunk, self._meta()])

    def _block_chunk(self, mid: str, b: _Block, text: str) -> Out:
        if b.kind == "tool_call":
            block: dict[str, Any] = {
                "type": "tool_call_chunk",
                "args": text,
                "index": b.index,
            }
            block["id"] = b.id if not b.sent_id else None
            block["name"] = b.name if not b.sent_name else None
            b.sent_id = b.sent_id or b.id is not None
            b.sent_name = b.sent_name or b.name is not None
            return self._chunk(mid, block)
        return self._chunk(mid, {"type": b.kind, b.kind: text, "index": b.index})

    def _on_message_delta(self, e: dict[str, Any]) -> list[Out]:
        mid = e["message_id"]
        live = self._live.setdefault(mid, _Live())
        if (call := e.get("tool_call")) is not None:
            b = live.block("tool_call", call.get("index", 0))
            b.id = b.id or call.get("id")
            b.name = b.name or call.get("name")
            text = call.get("args") or ""
        else:
            kind = "reasoning" if e.get("reasoning") else "text"
            text = e.get(kind) or ""
            if not text:
                return []
            b = live.block(kind)
        b.text += text
        return [self._block_chunk(mid, b, text)]

    def _complete(self, mid: str, live: _Live, message: dict[str, Any]) -> list[Out]:
        """What the deltas of a message didn't cover, so they add up to it."""
        out: list[Out] = []
        for kind in ("reasoning", "text"):
            whole, sent = message.get(kind) or "", live.text(kind)
            if len(whole) > len(sent) and whole.startswith(sent):
                out.append(self._block_chunk(mid, live.block(kind), whole[len(sent) :]))
        for i, call in enumerate(message.get("tool_calls") or []):
            b = next(
                (x for x in live.blocks if x.kind == "tool_call" and x.id == call.get("id")),
                None,
            ) or next(
                (x for x in live.blocks if x.kind == "tool_call" and x.call_index == i),
                None,
            )
            if b is None:
                continue
            b.id, b.name = b.id or call.get("id"), b.name or call.get("name")
            whole = call.get("args_text") or ""
            rest = whole[len(b.text) :] if whole.startswith(b.text) else ""
            if rest or not (b.sent_id and b.sent_name):
                out.append(self._block_chunk(mid, b, rest))
        return out

    def _on_message(self, e: dict[str, Any]) -> list[Out]:
        message = e["message"]
        mid = message["id"]
        m: dict[str, Any] = {
            "type": "ai",
            "id": mid,
            "content": _ai_content(
                message.get("text") or "",
                message.get("reasoning") or "",
            ),
            "tool_calls": [
                {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "args": c.get("args") or {},
                    "type": "tool_call",
                }
                for c in message.get("tool_calls") or []
            ],
        }
        live = self._live.pop(mid, None)
        out = self._complete(mid, live, message) if live is not None else []
        return out + self._emit(m, streamed=live is not None)

    def _on_tool_start(self, e: dict[str, Any]) -> list[Out]:
        self._tool_names[e["tool_call_id"]] = e.get("name", "")
        payload = {
            "event": "on_tool_start",
            "toolCallId": e["tool_call_id"],
            "name": e.get("name"),
            "input": e.get("args"),
        }
        return [Out("tools", payload)]

    def _on_tool_output(self, e: dict[str, Any]) -> list[Out]:
        call_id = e["tool_call_id"]
        payload = {
            "event": "on_tool_event",
            "toolCallId": call_id,
            "name": self._tool_names.get(call_id, e.get("name")),
            "data": e.get("text"),
        }
        return [Out("tools", payload)]

    def _on_tool_end(self, e: dict[str, Any]) -> list[Out]:
        call_id = e["tool_call_id"]
        self._tool_names.pop(call_id, None)
        error = bool(e.get("is_error"))
        payload = {
            "event": "on_tool_error" if error else "on_tool_end",
            "toolCallId": call_id,
            "name": e.get("name"),
            "output": e.get("output"),
        }
        m = {
            "type": "tool",
            "id": "tool-" + call_id,
            "tool_call_id": call_id,
            "name": e.get("name"),
            "content": e.get("output"),
            "status": "error" if error else "success",
        }
        return [Out("tools", payload), *self._emit(m, streamed=False)]

    def _on_custom(self, e: dict[str, Any]) -> list[Out]:
        return [Out("custom", e.get("data"))]

    def _on_interrupt(self, e: dict[str, Any]) -> list[Out]:
        interrupt = e["interrupt"]
        self.interrupts = [i for i in self.interrupts if i.get("id") != interrupt.get("id")]
        self.interrupts.append(interrupt)
        return []

    def _on_interrupt_withdrawn(self, e: dict[str, Any]) -> list[Out]:
        self.interrupts = [i for i in self.interrupts if i.get("id") != e.get("interrupt_id")]
        return []

    def _partial(self, mid: str, live: _Live, reason: str | None) -> dict[str, Any]:
        m: dict[str, Any] = {
            "type": "ai",
            "id": mid,
            "content": _ai_content(live.text("text"), live.text("reasoning")),
            "tool_calls": [],
        }
        if reason is not None:
            m["response_metadata"] = {"interrupted": True, "interrupted_reason": reason}
        return m

    def _emit(self, m: dict[str, Any], *, streamed: bool) -> list[Out]:
        self._upsert(self.messages, m)
        out = [] if streamed else [Out("messages", [m, self._meta()])]
        return [
            *out,
            Out("messages/complete", [m]),
            Out("updates", {NODE: {"messages": [m]}}),
            Out("values", self.values()),
        ]

    @staticmethod
    def _upsert(messages: list[dict[str, Any]], m: dict[str, Any]) -> None:
        """Add a message, or replace the one with its id, so applying an event twice is harmless."""
        for i, existing in enumerate(messages):
            if existing.get("id") == m.get("id"):
                messages[i] = m
                return
        messages.append(m)


def message_id(run_id: str, index: int) -> str:
    """A stable id for a run's input message that came without one."""
    return str(uuid.uuid5(uuid.UUID(str(run_id)), f"input-{index}"))
