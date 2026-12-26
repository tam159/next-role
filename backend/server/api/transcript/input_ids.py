"""Ids for a run's input messages, derived from the run id.

``/transcript`` finds where each run's turn starts by looking for these ids in
the thread's messages, without reading the run's checkpoints. Ids go only into
channels whose reducer turns the input into messages, by the same rules as
``add_messages``. Strings and ``[role, content]`` pairs become the messages the
reducer would make from them, with ids, since the reducer would otherwise give
them random ones; a message that already has an id keeps it. An empty id counts as missing, as langgraph's
``ensure_message_ids`` counts it for dicts, so two such messages in one input
don't collapse into one.
"""

# TODO: graphs that write TranscriptChannels won't need these ids; they stay
# for the head-based read of graphs and threads without the channel.
# TODO: remove these ids once inputs reach the run with ids of their own. The
# langchain-core default-id proposal covers message objects, not the dicts,
# strings and pairs HTTP inputs arrive as:
# https://app.notion.com/p/422808527b178113b4a5c0fd9522b9ef

import uuid
from typing import Any, Literal, get_args

from langchain_core.messages import convert_to_messages
from langgraph.channels.binop import BinaryOperatorAggregate
from langgraph.graph.message import add_messages

try:
    from langgraph.channels.delta import DeltaChannel
    from langgraph.graph.message import _messages_delta_reducer
except ImportError:  # langgraph < 1.2
    DeltaChannel = None  # ty: ignore[invalid-assignment]
    _messages_delta_reducer = None  # ty: ignore[invalid-assignment]


def input_message_id(run_id: str, key: str, index: int) -> str:
    return str(uuid.uuid5(uuid.UUID(run_id), f"input:{key}:{index}"))


def _messages_channel(channel: Any) -> Literal["add_messages", "delta"] | None:
    if isinstance(channel, BinaryOperatorAggregate):
        return "add_messages" if channel.operator is add_messages else None
    if DeltaChannel is None or not isinstance(channel, DeltaChannel):
        return None
    return "delta" if channel.reducer is _messages_delta_reducer else None


# The roles and types langchain_core's convert_to_messages turns into messages.
MessageRole = Literal[
    "human",
    "user",
    "ai",
    "assistant",
    "system",
    "developer",
    "function",
    "tool",
]
_MESSAGE_ROLES: frozenset[str] = frozenset(get_args(MessageRole))


def is_message_dict(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and "content" in item
        and (item.get("type") in _MESSAGE_ROLES or item.get("role") in _MESSAGE_ROLES)
    )


def with_id(item: Any, message_id: str) -> Any:
    if is_message_dict(item):
        if item.get("id") in (None, ""):
            return {**item, "id": message_id}
        return item
    if isinstance(item, str):
        return {"type": "human", "content": item, "id": message_id}
    if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str):
        role, content = item
        return {"role": role, "content": content, "id": message_id}
    return item


def assign_input_message_ids(channels: dict[str, Any], input: Any, run_id: str) -> Any:
    if not isinstance(input, dict):
        return input
    out = dict(input)
    for key, value in input.items():
        if _messages_channel(channels.get(key)) is None:
            continue
        items = value if isinstance(value, list) else [value]
        updated = [
            _stamped(item, input_message_id(run_id, key, index)) for index, item in enumerate(items)
        ]
        out[key] = updated if isinstance(value, list) else updated[0]
    return out


def _stamped(item: Any, message_id: str) -> Any:
    if is_message_dict(item):
        return with_id(item, message_id)
    if not is_message_dict(with_id(item, message_id)):
        return item
    # Not as a dict: langchain-core turns a dict's empty content into "", where
    # it keeps a pair's [] as is.
    try:
        [message] = convert_to_messages([item])
    except KeyError, ValueError, NotImplementedError:
        # The reducer rejects it the same way inside the run.
        return item
    message.id = message_id
    return message
