"""LangChain and LangGraph data to transcript ``records``.

- A human message among a run's inputs -> a ``MessageItem`` in ``Turn.inputs``.
- An AI message's text or reasoning -> a ``MessageItem``, with ``end_reason``
  from its response metadata.
- Each of an AI message's tool calls -> a ``ToolCallItem``; a ``task`` call
  also gets a ``Subagent`` card.
- A tool message -> its ``ToolCallItem``'s ``output`` and ``status``.
- An interrupt -> an ``InterruptItem`` after the tool call it gates, or at the
  end of the turn; the resume that answers it sets ``answer``.
- Text past ``MAX_TEXT_CHARS`` -> a preview ``TextBlock`` with its ``size``.
- A message's content -> langchain-core's standard blocks for it
  (``content_blocks``), in the transcript's shape.
"""

from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING, Any, Literal, cast

import structlog
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.api.transcript.records import (
        ContentBlock,
        DataBlock,
        EndReason,
        InputItem,
        InputStatus,
        InterruptItem,
        Item,
        MessageItem,
        MessageStatus,
        Role,
        TextBlock,
        ToolCallItem,
        ToolCallStatus,
        Turn,
    )

logger = structlog.stdlib.get_logger(__name__)

# Messages

# Text past this many characters is sent as a preview with its full size.
MAX_TEXT_CHARS = 32_768
PREVIEW_CHARS = 4_096

TextKind = Literal["text", "reasoning"]

# Chunk classes and chat roles, as LangChain's message types.
_MESSAGE_TYPE_FOR_ALIAS = {
    "HumanMessageChunk": "human",
    "user": "human",
    "AIMessageChunk": "ai",
    "assistant": "ai",
    "ToolMessageChunk": "tool",
}

_ROLE_FOR_MESSAGE_TYPE: dict[str, Role] = {
    "human": "user",
    "ai": "assistant",
    "tool": "tool",
    "system": "system",
}

# Each provider's stop or finish reason. Anything else is "other".
_END_REASON_FOR_STOP_REASON: dict[str, EndReason] = {
    "end_turn": "end_turn",
    "stop": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "tool_calls": "tool_use",
    "max_tokens": "max_tokens",
    "length": "max_tokens",
    "refusal": "refusal",
    "content_filter": "refusal",
}


def as_dict(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        return message
    if hasattr(message, "model_dump"):
        return message.model_dump()
    return dict(message)


def message_type(message: dict[str, Any]) -> str:
    """The LangChain message type: ``human``, ``ai``, ``tool``, ``system`` or other."""
    kind = message.get("type") or message.get("role") or ""
    return _MESSAGE_TYPE_FOR_ALIAS.get(kind, kind)


def is_summary(message: dict[str, Any]) -> bool:
    """Summaries are written into the turn that triggered them, not said in it."""
    kwargs = message.get("additional_kwargs") or {}
    return kwargs.get("lc_source") == "summarization"


def shown(message: dict[str, Any]) -> tuple[Any, ...]:
    """What the transcript shows of a message, to tell whether a resend
    changed it."""
    calls = [(c.get("id"), c.get("name"), c.get("args")) for c in message.get("tool_calls") or []]
    return (message_type(message), message.get("content"), calls)


def text_block(kind: TextKind, text: str) -> TextBlock:
    if len(text) <= MAX_TEXT_CHARS:
        return {"type": kind, "text": text}
    return {
        "type": kind,
        "text": text[:PREVIEW_CHARS],
        "truncated": True,
        "size": len(text.encode("utf-8")),
    }


_DATA_URL = re.compile(r"data:(?P<mime_type>[^;,]+);base64,(?P<base64>.*)", re.DOTALL)
_DATA_KINDS: frozenset[str] = frozenset({"image", "audio", "video", "file"})


def _shimmed(
    block: str | dict[str, Any],
    index: int,
    has_provider: bool,
) -> list[str | dict[str, Any]]:
    """A block langchain-core misreads or doesn't read yet (LC-790), in a
    form it reads."""
    if not isinstance(block, dict):
        return [block]
    kind = block.get("type")
    source = block.get("source")
    if kind == "image_url" and isinstance(block.get("image_url"), str):
        return [{**block, "image_url": {"url": block["image_url"]}}]
    if kind == "input_image":
        if block.get("image_url"):
            return [{"type": "image_url", "image_url": {"url": block["image_url"]}}]
        return [{"type": "image", "file_id": block.get("file_id")}]
    if kind == "input_file":
        named = {"filename": block["filename"]} if block.get("filename") else {}
        if block.get("file_url"):
            return [{"type": "file", "url": block["file_url"], **named}]
        found = {k: block[k] for k in ("file_data", "file_id", "filename") if k in block}
        return [{"type": "file", "file": found}]
    is_file_source = isinstance(source, dict) and source.get("type") == "file"
    if kind in ("image", "document") and is_file_source:
        file_kind = "image" if kind == "image" else "file"
        return [{"type": file_kind, "file_id": source.get("file_id")}]
    if kind == "file" and block.get("source_type") == "text":
        # LangChain v0 keeps a text file's contents in ``url``.
        text = _text(block.get("url"), block.get("text"))
        return [{"type": "text-plain", "text": text, "mime_type": "text/plain"}]
    if kind == "refusal":
        return [{"type": "text", "text": block.get("refusal")}]
    if has_provider:
        return [block]
    position = block.get("index", index)
    if kind == "thinking":
        return [
            {"type": "reasoning", "reasoning": block.get("thinking"), "index": position},
        ]
    summary = block.get("summary")
    if kind == "reasoning" and isinstance(summary, list):
        return [
            {
                "type": "reasoning",
                "reasoning": part.get("text"),
                "index": f"{position}_{part.get('index', i)}",
            }
            for i, part in enumerate(summary)
            if isinstance(part, dict)
        ]
    return [block]


# What langchain-core raises on a block missing a field it reads.
_UNREADABLE = (KeyError, TypeError, ValueError, AttributeError)


def standard_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    """A message's content as LangChain's standard content blocks, which
    ``AIMessage`` reads through its provider's translator. Run input isn't
    validated down to its blocks, so blocks langchain-core can't read are
    left out."""
    content = message.get("content")
    if not isinstance(content, (str, list)):
        return []
    meta = message.get("response_metadata")
    meta = meta if isinstance(meta, dict) else {}
    kwargs = message.get("additional_kwargs")
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    if isinstance(content, str):
        return _standard(message, content, kwargs, meta)
    has_provider = bool(meta.get("model_provider"))
    shimmed = [
        each
        for index, block in enumerate(content)
        if isinstance(block, (str, dict))
        for each in _shimmed(block, index, has_provider)
    ]
    try:
        return _standard(message, shimmed, kwargs, meta)
    except _UNREADABLE as error:
        logger.warning(
            "Transcript left out content blocks langchain-core can't read",
            message_id=message.get("id"),
            error=repr(error),
        )
    readable: list[dict[str, Any]] = []
    for block in shimmed:
        with contextlib.suppress(*_UNREADABLE):
            readable.extend(_standard(message, [block], {}, meta))
    return readable


def _standard(
    message: dict[str, Any],
    content: str | list[str | dict[str, Any]],
    kwargs: dict[str, Any],
    meta: dict[str, Any],
) -> list[dict[str, Any]]:
    if message_type(message) != "ai":
        if isinstance(content, str):
            return [{"type": "text", "text": content}] if content else []
        # Only ``AIMessage`` reads more than a message's content.
        return HumanMessage(content=content).content_blocks
    if isinstance(content, list) and meta.get("output_version") == "v1":
        return cast("list[dict[str, Any]]", content)
    if isinstance(content, str) and not kwargs and not meta.get("model_provider"):
        return [{"type": "text", "text": content}] if content else []
    cls = AIMessageChunk if message.get("type") == "AIMessageChunk" else AIMessage
    said = cls(content=content, additional_kwargs=kwargs, response_metadata=meta)
    return said.content_blocks


def _text(*values: Any) -> str:
    """The first non-empty string: run input isn't validated down to its
    content blocks, so a field may hold anything."""
    return next((v for v in values if isinstance(v, str) and v), "")


def text_of(block: dict[str, Any]) -> tuple[TextKind, str] | None:
    kind = block.get("type")
    if kind == "text":
        return "text", _text(block.get("text"))
    if kind == "reasoning" and "reasoning" in block:
        return "reasoning", _text(block.get("reasoning"))
    if kind == "text-plain" and "text" in block:
        return "text", _text(block.get("text"))
    return None


def _filename(block: dict[str, Any]) -> str | None:
    extras = block.get("extras")
    extras = extras if isinstance(extras, dict) else {}
    metadata = extras.get("metadata")
    for holder in (block, extras, metadata if isinstance(metadata, dict) else {}):
        name = holder.get("filename") or holder.get("file_name")
        if isinstance(name, str) and name:
            return name
    return None


def _extras(block: dict[str, Any]) -> dict[str, Any]:
    """The ``extras`` keys the transcript passes on. The rest are what
    langchain-core's translators and providers put there, such as a filename
    the block already shows."""
    extras = block.get("extras")
    extras = extras if isinstance(extras, dict) else {}
    # Deep Agents releases before it moved the digest into ``extras`` wrote it
    # at the top level, and threads keep those blocks.
    digest = extras.get("deepagents_blob", block.get("deepagents_blob"))
    return {"deepagents_blob": digest} if isinstance(digest, str) and digest else {}


def data_block(block: dict[str, Any]) -> DataBlock | None:
    """An image, audio, video or file standard block in the transcript's shape:
    a data URL becomes ``base64`` and ``mime_type``, and a file keeps its
    name."""
    kind = block.get("type")
    if kind == "text-plain":
        kind = "file"
        block = {"mime_type": "text/plain", **block}
    if kind not in _DATA_KINDS:
        return None
    url, base64, mime_type = (
        block.get("url"),
        block.get("base64"),
        block.get("mime_type"),
    )
    data_url = _DATA_URL.fullmatch(url) if isinstance(url, str) else None
    if data_url is not None:
        url, base64, mime_type = None, data_url["base64"], data_url["mime_type"]
    found: dict[str, Any] = {"type": kind}
    if isinstance(url, str) and url:
        found["url"] = url
    # A2A writes a zero-byte file as empty ``base64``.
    if isinstance(base64, str) and (base64 or kind == "file"):
        found["base64"] = base64
    file_id = block.get("file_id")
    if isinstance(file_id, str) and file_id:
        found["file_id"] = file_id
    extras = _extras(block)
    # A block with no bytes or link is kept only when its ``extras`` may say
    # where they are.
    if len(found) == 1 and not extras:
        return None
    if isinstance(mime_type, str) and mime_type:
        found["mime_type"] = mime_type
    filename = _filename(block) if kind == "file" else None
    if filename:
        found["filename"] = filename
    if extras:
        found["extras"] = extras
    return cast("DataBlock", found)


def content_blocks(message: dict[str, Any]) -> list[ContentBlock]:
    """A message's text, reasoning, images, audio, video and files."""
    blocks: list[ContentBlock] = []
    for block in standard_blocks(message):
        if (text := text_of(block)) is not None:
            if text[1]:
                blocks.append(text_block(*text))
        elif data := data_block(block):
            blocks.append(data)
    return blocks


def end_reason(message: dict[str, Any]) -> EndReason | None:
    meta = message.get("response_metadata") or {}
    raw = meta.get("stop_reason") or meta.get("finish_reason")
    if raw is None:
        return None
    return _END_REASON_FOR_STOP_REASON.get(raw, "other")


def message_item(message: dict[str, Any], status: MessageStatus) -> MessageItem:
    kind = message_type(message)
    role = _ROLE_FOR_MESSAGE_TYPE.get(kind, kind)
    item: MessageItem = {
        "type": "message",
        "id": message.get("id"),
        "role": role,
        "status": status,
        "content": content_blocks(message),
    }
    if role == "assistant":
        item["name"] = message.get("name")
        item["end_reason"] = end_reason(message) if status == "completed" else None
    return item


def input_item(message: dict[str, Any], status: InputStatus) -> InputItem:
    kind = message_type(message)
    return {
        "type": "message",
        "id": message.get("id"),
        "role": _ROLE_FOR_MESSAGE_TYPE.get(kind, kind),
        "status": status,
        "content": content_blocks(message),
    }


def messages_to_items(
    messages: list[dict[str, Any]],
    input_ids: set[str],
    input_status: InputStatus = "delivered",
) -> tuple[list[InputItem], list[Item]]:
    """A turn's stored messages as ``(inputs, items)``."""
    inputs: list[InputItem] = []
    items: list[Item] = []
    calls: dict[str | None, ToolCallItem] = {}
    for message in messages:
        kind = message_type(message)
        if kind == "human" and message.get("id") in input_ids:
            inputs.append(input_item(message, input_status))
        elif kind == "ai":
            if content_blocks(message):
                items.append(message_item(message, "completed"))
            for call in message.get("tool_calls") or []:
                item = tool_call_item(call, "running")
                calls[item["id"]] = item
                items.append(item)
        elif kind == "tool" and message.get("tool_call_id") in calls:
            complete_tool_call(calls[message["tool_call_id"]], message)
        else:
            items.append(message_item(message, "completed"))
    return inputs, items


# Tool calls

# The tool a deep agent delegates to a subagent with.
SUBAGENT_TOOL = "task"


def tool_call_item(call: dict[str, Any], status: ToolCallStatus) -> ToolCallItem:
    item: ToolCallItem = {
        "type": "tool_call",
        "id": call.get("id"),
        "name": call.get("name"),
        "args": call.get("args"),
        "status": status,
        "output": None,
    }
    if call.get("name") == SUBAGENT_TOOL:
        args = call.get("args")
        item["subagent"] = {
            "name": args.get("subagent_type") if isinstance(args, dict) else None,
            "status": "pending",
        }
    return item


def complete_tool_call(item: ToolCallItem, tool_message: dict[str, Any]) -> None:
    """Record a tool message as its call's result."""
    item["status"] = "error" if tool_message.get("status") == "error" else "completed"
    item["output"] = content_blocks(tool_message)
    if subagent := item.get("subagent"):
        subagent["status"] = item["status"]


def end_open_tool_calls(items: Sequence[Item]) -> None:
    """Mark a finished turn's tool calls that have no result incomplete."""
    for item in items:
        if item["type"] == "tool_call" and item["status"] in (
            "running",
            "awaiting_approval",
        ):
            item["status"] = "incomplete"


# Interrupts


def _action_requests(interrupt: dict[str, Any]) -> list[dict[str, Any]]:
    value = interrupt.get("value")
    requests = value.get("action_requests") if isinstance(value, dict) else None
    if not isinstance(requests, list):
        return []
    return [wanted for wanted in requests if isinstance(wanted, dict)]


def _asks_for(wanted: dict[str, Any], call: ToolCallItem) -> bool:
    return call.get("name") == wanted.get("name") and call.get("args") == wanted.get(
        "args",
    )


def gated_tool_calls(
    interrupt: dict[str, Any],
    calls: list[ToolCallItem],
) -> list[ToolCallItem]:
    """The tool calls a human-in-the-loop request holds for approval, in the
    order it asks about them.

    The request names each tool and its arguments but not the call id, so this
    matches on both, newest call first, each call at most once.
    """
    gated: list[ToolCallItem] = []
    taken: set[str | None] = set()
    for wanted in _action_requests(interrupt):
        for call in reversed(calls):
            if call["id"] not in taken and _asks_for(wanted, call):
                gated.append(call)
                taken.add(call["id"])
                break
    return gated


def unique_gates(
    interrupts: list[dict[str, Any]],
    calls: list[ToolCallItem],
) -> list[list[str | None]] | None:
    """The ids of the tool calls each interrupt gates, when ``calls`` leave no
    doubt: each request names exactly one of them, and no two requests name the
    same one. ``None`` otherwise, as after an edit or a repeated call."""
    gates: list[list[str | None]] = []
    taken: set[str | None] = set()
    for interrupt in interrupts:
        ids = []
        for wanted in _action_requests(interrupt):
            named = [call["id"] for call in calls if _asks_for(wanted, call)]
            if len(named) != 1 or named[0] in taken:
                return None
            taken.add(named[0])
            ids.append(named[0])
        gates.append(ids)
    return gates


def resume_answer(command: dict[str, Any] | None, interrupt_id: str | None) -> Any:
    """What a resume's ``command`` answered an interrupt with."""
    if not isinstance(command, dict) or "resume" not in command:
        return None
    resume = command["resume"]
    if isinstance(resume, dict) and interrupt_id in resume:
        return resume[interrupt_id]
    return resume


def _interrupt_item(
    interrupt: dict[str, Any],
    gated: list[ToolCallItem],
) -> InterruptItem:
    """``tool_call_id`` is the first call the request asks about."""
    return {
        "type": "interrupt",
        "id": interrupt.get("id"),
        "tool_call_id": gated[0]["id"] if gated else None,
        "value": interrupt.get("value"),
        "status": "pending",
        "answer": None,
    }


def _answer(item: InterruptItem, command: dict[str, Any] | None) -> None:
    item["status"] = "resolved"
    item["answer"] = resume_answer(command, item["id"])


def pending_interrupt(
    interrupt: dict[str, Any],
    gated: list[ToolCallItem],
) -> tuple[InterruptItem, list[ToolCallItem]]:
    """A pending ``InterruptItem`` for the tool calls it gates, and those of
    them that were running and are now awaiting approval."""
    item = _interrupt_item(interrupt, gated)
    held = [call for call in gated if call["status"] == "running"]
    for call in held:
        call["status"] = "awaiting_approval"
    return item, held


def resolve_interrupt(
    item: InterruptItem,
    command: dict[str, Any] | None,
    calls: list[ToolCallItem],
) -> list[ToolCallItem]:
    """Mark an interrupt answered by a resume's ``command``, and return the tool
    calls it gated, now back to running."""
    _answer(item, command)
    awaiting = [call for call in calls if call["status"] == "awaiting_approval"]
    released = gated_tool_calls({"value": item["value"]}, awaiting)
    for call in released:
        call["status"] = "running"
    return released


def place_interrupt(
    items: list[Item],
    interrupt: dict[str, Any],
    command: dict[str, Any] | None = None,
    call_ids: Sequence[str | None] | None = None,
) -> None:
    """Add an interrupt to a turn's items, resolved by ``command`` when a
    resume answered it, unless the turn has it already.

    A human-in-the-loop request gates tool calls: those of ``call_ids`` when
    given, else the ones in ``items`` it names. It goes right after the last of
    them; any other interrupt goes at the end of the turn.
    """
    if any(i["type"] == "interrupt" and i["id"] == interrupt.get("id") for i in items):
        return
    calls = [i for i in items if i["type"] == "tool_call"]
    if call_ids is None:
        gated = gated_tool_calls(interrupt, calls)
    else:
        by_id = {call["id"]: call for call in calls}
        gated = [by_id[call_id] for call_id in call_ids if call_id in by_id]
    if command is None:
        item, _ = pending_interrupt(interrupt, gated)
    else:
        item = _interrupt_item(interrupt, gated)
        _answer(item, command)
    gated_ids = {call["id"] for call in gated}
    position = next(
        (i + 1 for i, e in reversed(list(enumerate(items))) if e["id"] in gated_ids),
        len(items),
    )
    items.insert(position, item)


# Turns


def history_turn(thread_id: str, messages: list[dict[str, Any]]) -> Turn:
    """The turn of the messages from before the thread's first run, which no
    run said: a state update's, or ones the first run resent."""
    _, items = messages_to_items(messages, set())
    end_open_tool_calls(items)
    return {
        "id": thread_id,
        "status": "completed",
        "run_ids": [],
        "inputs": [],
        "items": items,
    }
