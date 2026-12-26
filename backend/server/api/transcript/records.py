"""What ``/transcript`` and the ``transcript`` stream send.

A thread's conversation is a list of turns, and each turn a list of items:
messages, tool calls and interrupts. Both endpoints build the same ids, so a
client replaces what it has by id: a turn's id is the run that started it, a
message item keeps its message id, a tool call its tool-call id and an
interrupt its interrupt id. The messages a thread held before its first run
(a state update's, or ones its first run resent) are the oldest turn, with the
thread's id and no runs.

``convert`` builds these from LangChain and LangGraph data.
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

Role = Literal["user", "assistant", "tool", "system"]

# A message being streamed is in progress until its stored message completes
# it; one a retried model call replaced is discarded. One a failed run cut off
# is incomplete until the run's end, then discarded unless the run's stored
# turn has it.
MessageStatus = Literal["in_progress", "completed", "incomplete", "discarded"]

# A tool call is in progress while its arguments stream, then running until its
# result arrives. A human-in-the-loop interrupt holds it at awaiting_approval.
# One its turn ended without a result, such as a call a new turn left
# unapproved, is incomplete.
ToolCallStatus = Literal[
    "in_progress",
    "running",
    "awaiting_approval",
    "completed",
    "error",
    "incomplete",
    "discarded",
]

# A pending interrupt a new turn left unanswered is discarded.
InterruptStatus = Literal["pending", "resolved", "discarded"]

SubagentStatus = Literal["pending", "completed", "error"]

# Why the model stopped, the same for every provider.
EndReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "other"]

# Whether the agent got a turn's input: queued until its run starts, then
# delivered, or undelivered when the run ended before the input reached state.
InputStatus = Literal["queued", "delivered", "undelivered"]

TurnStatus = Literal["queued", "running", "paused", "completed", "error", "cancelled"]

# A turn whose last run hasn't finished.
ACTIVE_TURN_STATUSES: frozenset[TurnStatus] = frozenset({"queued", "running"})


class TextBlock(TypedDict):
    type: Literal["text", "reasoning"]
    text: str
    truncated: NotRequired[bool]
    # Bytes of the full text, when ``text`` is a preview.
    size: NotRequired[int]


class _DataBlock(TypedDict):
    """LangChain's standard data block: a ``url``, the bytes as ``base64``
    with their ``mime_type``, or a ``file_id`` in the model provider's file
    store. ``extras`` holds what the transcript doesn't model, such as the
    ``deepagents_blob`` digest a block Deep Agents moved out of thread state
    carries in place of its bytes."""

    url: NotRequired[str]
    base64: NotRequired[str]
    mime_type: NotRequired[str]
    file_id: NotRequired[str]
    extras: NotRequired[dict[str, Any]]


class ImageBlock(_DataBlock):
    type: Literal["image"]


class AudioBlock(_DataBlock):
    type: Literal["audio"]


class VideoBlock(_DataBlock):
    type: Literal["video"]


class FileBlock(_DataBlock):
    """A document, such as a PDF, that isn't an image, audio or video."""

    type: Literal["file"]
    filename: NotRequired[str]


DataBlock = ImageBlock | AudioBlock | VideoBlock | FileBlock

ContentBlock = TextBlock | DataBlock


class Subagent(TypedDict):
    name: str | None
    status: SubagentStatus


class MessageItem(TypedDict):
    type: Literal["message"]
    id: str | None
    # A ``Role``, or another LangChain message type as it is.
    role: Role | str
    status: MessageStatus
    content: list[ContentBlock]
    # Assistant messages only.
    name: NotRequired[str | None]
    end_reason: NotRequired[EndReason | None]


class InputItem(TypedDict):
    type: Literal["message"]
    id: str | None
    role: Role | str
    status: InputStatus
    content: list[ContentBlock]


class ToolCallItem(TypedDict):
    type: Literal["tool_call"]
    id: str | None
    name: str | None
    # The JSON text so far while in progress, as ``args`` deltas extend it.
    args: Any
    status: ToolCallStatus
    output: list[ContentBlock] | None
    # ``task`` calls only.
    subagent: NotRequired[Subagent]


class InterruptItem(TypedDict):
    type: Literal["interrupt"]
    id: str | None
    # The tool call a human-in-the-loop request holds for approval.
    tool_call_id: str | None
    value: Any
    status: InterruptStatus
    answer: Any


Item = MessageItem | ToolCallItem | InterruptItem


class TurnHeader(TypedDict):
    """A turn without its items, as the stream's ``turn`` event sends it: the
    stream sends each item as its own event."""

    id: str
    status: TurnStatus
    run_ids: list[str]
    inputs: list[InputItem]


class Turn(TurnHeader):
    items: list[Item]
