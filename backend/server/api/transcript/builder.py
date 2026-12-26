"""Build a page of ``/transcript``: the turns on the active branch (``turns``),
each converted to its record (``records``)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from server.api.transcript import convert, records
from server.api.transcript.codec import (
    Cursor,
    Position,
    encode_cursor,
    encode_position,
)
from server.api.transcript.history import ThreadHistory, checkpoint_id
from server.api.transcript.status import page_status
from server.api.transcript.turns import Turn, resolve_turns

if TYPE_CHECKING:
    from server.grpc_common.proto import core_api_pb2 as pb

# How many of the newest turns ``stored_turn`` searches, then searches again;
# queued runs' turns come before a finishing run's.
STORED_TURN_SEARCH = (5, 50)


async def stored_turn(
    conn: Any,
    thread_id: str,
    auth_filters: list[pb.AuthFilter],
    run_id: str,
    turn_id: str | None = None,
) -> records.Turn | None:
    """The ``/transcript`` turn a run belongs to, or the turn ``turn_id``,
    among the newest ones."""
    for limit in STORED_TURN_SEARCH:
        page = await build_page(
            conn,
            thread_id,
            auth_filters=auth_filters,
            # Only the turns are used, not the page's position.
            latest=None,
            limit=limit,
            cursor=None,
            as_messages=False,
        )
        found = next(
            (t for t in page["turns"] if run_id in t["run_ids"] or t["id"] == turn_id),
            None,
        )
        if found is not None or page["next_cursor"] is None:
            return found
    return None


async def build_page(
    conn: Any,
    thread_id: str,
    *,
    auth_filters: list[pb.AuthFilter],
    latest: str | None,
    limit: int,
    cursor: Cursor | None,
    as_messages: bool,
) -> dict[str, Any]:
    """``latest`` is the stream's newest id, read before this call so the
    page's position replays anything newer than the page."""
    async with ThreadHistory.open(conn, thread_id) as history:
        head = await history.head()
        turns, before_first, next_cursor = await resolve_turns(
            history,
            head,
            auth_filters,
            cursor=cursor,
            limit=limit,
        )
    body: dict[str, Any] = {
        "next_cursor": encode_cursor(next_cursor) if next_cursor else None,
        "position": encode_position(
            Position(
                thread_id,
                latest,
                -1,
                checkpoint_id(head),
                read_at=int(time.time() * 1000) if latest is None else None,
            ),
        ),
    }
    if as_messages:
        body["messages"] = [
            *before_first,
            *(m for turn in reversed(turns) for m in turn.messages),
        ]
    else:
        body["turns"] = [_turn_record(turn) for turn in turns]
        if before_first:
            body["turns"].append(convert.history_turn(thread_id, before_first))
    return body


def _turn_record(turn: Turn) -> records.Turn:
    inputs, items = convert.messages_to_items(
        list(turn.messages),
        set(turn.input_ids),
        turn.input_status,
    )
    status = page_status(
        turn.runs[-1].get("status"),
        has_pending_interrupts=bool(turn.pending_interrupts),
    )
    for resolved in turn.resolved_interrupts:
        convert.place_interrupt(
            items,
            resolved.interrupt,
            resolved.command,
            resolved.call_ids,
        )
    # A queued answer leaves its turn queued with the interrupt still pending.
    if status in ("paused", "queued"):
        for interrupt in turn.pending_interrupts:
            convert.place_interrupt(items, interrupt)
    elif status not in records.ACTIVE_TURN_STATUSES:
        convert.end_open_tool_calls(items)
    return {
        "id": turn.id,
        "status": status,
        "run_ids": [str(r["run_id"]) for r in turn.runs],
        "inputs": inputs,
        "items": items,
    }
