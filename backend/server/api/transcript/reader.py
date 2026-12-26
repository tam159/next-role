"""The ``transcript`` mode of the thread stream.

Each reader replays the thread's buffered events through a fresh projection,
from the first event of the oldest run the seed has in progress, or from the
client's position when that is older, so in-progress items have all their
text and true offsets.
The branch guard decides whether each event still fits the client's view, and
the cursor what of the projection's records the client lacks.

A position the buffer can no longer serve gets a ``reset``, and so does an
event the branch guard finds off the client's branch; then the stream closes.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from uuid import UUID

from starlette.exceptions import HTTPException

from server.api.feature_flags import PREFER_GRPC_CHECKPOINTER
from server.api.grpc.ops import Runs, Threads
from server.api.transcript.builder import build_page, stored_turn
from server.api.transcript.codec import decode_cursor, decode_position
from server.api.transcript.cursor import SSE, Cursor, expired
from server.api.transcript.events import (
    QueueChange,
    RunDone,
    RunStarted,
    classify,
)
from server.api.transcript.guard import BranchGuard, Reset
from server.api.transcript.history import ThreadHistory, interrupts_of
from server.api.transcript.projection import Emitted, Projection
from server.api.transcript.runs import input_messages, resent_count
from server.api.transcript.status import turn_status
from server.runtime.database import connect

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from server.api.grpc.ops.threads import StreamBounds
    from server.grpc_common.proto import core_api_pb2 as pb

SEED_TURNS = 5
# How far a seed reaches back past queued turns for the run they wait on.
MAX_SEED_TURNS = 100
# Checkpoints walked back from the head to find the client's.
BRANCH_WALK = 200
THREAD_STREAM_MODES = ["run_modes", "lifecycle", "state_update"]


def _reset(reason: str) -> SSE:
    return (b"reset", {"reason": reason}, None)


async def _seed(
    conn: Any,
    thread_id: str,
    auth_filters: list[pb.AuthFilter],
    latest: str | None,
) -> dict[str, Any]:
    """The newest turns, and older ones until the oldest isn't queued: queued
    turns come after the running one."""
    seed = await build_page(
        conn,
        thread_id,
        auth_filters=auth_filters,
        latest=latest,
        limit=SEED_TURNS,
        cursor=None,
        as_messages=False,
    )
    turns = seed["turns"]
    more = seed["next_cursor"]
    while more and turns[-1]["status"] == "queued" and len(turns) < MAX_SEED_TURNS:
        page = await build_page(
            conn,
            thread_id,
            auth_filters=auth_filters,
            latest=latest,
            limit=SEED_TURNS,
            cursor=decode_cursor(more, thread_id),
            as_messages=False,
        )
        turns.extend(page["turns"])
        more = page["next_cursor"]
    return seed


async def transcript_stream(
    thread_id: str,
    *,
    after: str | None,
    auth_filters: list[pb.AuthFilter],
    bounds: StreamBounds,
) -> AsyncIterator[SSE]:
    position = decode_position(after, thread_id) if after else None
    if position is not None and expired(position, bounds):
        yield _reset("expired")
        return

    async with connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn:
        seed = await _seed(conn, thread_id, auth_filters, bounds.latest)
        seed_position = decode_position(seed["position"], thread_id)
        head = seed_position.head

    async def get_run(run_id: str) -> Any:
        try:
            rows = await Runs.get(
                None,
                UUID(run_id),
                thread_id=UUID(thread_id),
                auth_filters=auth_filters,
            )
        except HTTPException as e:
            if e.status_code != HTTPStatus.NOT_FOUND:
                raise
            return None
        return await anext(rows, None)

    async def is_tip(checkpoint_id: str, run_id: str) -> bool:
        async with (
            connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn,
            ThreadHistory.open(conn, thread_id) as history,
        ):
            return await history.is_tip(checkpoint_id, run_id)

    async def has_checkpoint(checkpoint_id: str) -> bool:
        async with (
            connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn,
            ThreadHistory.open(conn, thread_id) as history,
        ):
            return await history.has(checkpoint_id)

    async def descends(checkpoint_id: str, ancestor: str) -> bool | None:
        async with (
            connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn,
            ThreadHistory.open(conn, thread_id) as history,
        ):
            return await history.descends(checkpoint_id, ancestor, BRANCH_WALK)

    async def paused_on(run_ids: list[str]) -> list[dict[str, Any]]:
        """The interrupts a turn's newest checkpoint holds."""
        async with (
            connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn,
            ThreadHistory.open(conn, thread_id) as history,
        ):
            for run_id in reversed(run_ids):
                snapshot = await history.last_checkpoint(run_id, channels=())
                if snapshot is not None:
                    return interrupts_of(snapshot)
        return []

    async def unanswered(event: RunStarted, run: Any) -> list[Emitted]:
        """What a new turn's start changes in the turn before it."""
        left = projection.left_behind(event.started, run)
        if left is None:
            return []
        turn_id, paused = left
        run_ids = projection.turns[turn_id]["run_ids"]
        if paused:
            last = await get_run(run_ids[-1])
            status = turn_status(last["status"] if last else "success")
            return projection.unanswered(turn_id, [], status)
        if cursor.has_all(event):
            return []
        return projection.unanswered(turn_id, await paused_on(run_ids), None)

    async def queue_changed(event: QueueChange) -> list[Emitted]:
        """What a run joining the queue, or leaving it without starting,
        changes on the page."""
        run_id = event.queued_run
        if run_id in projection.running or (
            projection.is_finished(run_id) and event.status != "deleted"
        ):
            return []
        if event.queued:
            if projection.knows_run(run_id):
                return []
            run = await get_run(run_id)
            # The page shows the conversation a queued run resends in the run's
            # turn, and moves it out when the run starts, so the turn waits for
            # that start.
            if run is None or resent_count(input_messages(run)):
                return []
        async with connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn:
            turns = (await _seed(conn, thread_id, auth_filters, None))["turns"]
            if not event.queued and not any(run_id in t["run_ids"] for t in turns):
                # A cancelled delayed run sits where it was requested.
                left = await stored_turn(conn, thread_id, auth_filters, run_id)
                if left is not None:
                    turns.append(left)
                elif projection.knows_run(run_id) and await get_run(run_id) is None:
                    # A rollback deleted the run.
                    raise Reset("branch")
        return projection.take_page(turns, run_id)

    projection = Projection(thread_id)
    projection.seed(seed["turns"])
    guard = BranchGuard(
        projection,
        get_run=get_run,
        is_tip=is_tip,
        has_checkpoint=has_checkpoint,
        descends=descends,
        seed_full=len(seed["turns"]) >= SEED_TURNS,
    )
    try:
        await guard.check_head(position.head if position is not None else None, head)
    except Reset as reset:
        yield _reset(reset.reason)
        return
    cursor = Cursor(
        projection,
        position,
        seeded_until=seed_position.stream_id,
        head=head,
        latest=bounds.latest,
    )
    for frame in cursor.open():
        yield frame

    events = Threads.Stream.join_event_streaming(
        thread_id,
        stream_modes=THREAD_STREAM_MODES,
        last_event_id=cursor.replay_from(projection.active_runs(), bounds.run_offsets),
        auth_filters=auth_filters,
    )
    async for raw in events:
        event = classify(*raw)
        if event is None:
            continue
        try:
            verdict = await guard.check(event, cursor)
        except Reset as reset:
            yield _reset(reset.reason)
            return
        if verdict is None:
            continue
        for frame in cursor.cross(event):
            yield frame
        if isinstance(event, QueueChange):
            if cursor.in_seed(event):
                if event.queued:
                    # A run that doesn't keep its events has only this one.
                    queued = projection.run_turn.get(event.queued_run)
                    if queued is not None and projection.is_over(queued):
                        for frame in cursor.refresh(event, queued):
                            yield frame
                    continue
                try:
                    await guard.check_left_queue(event, cursor)
                except Reset as reset:
                    yield _reset(reset.reason)
                    return
                # The seed has the change, which can move a delayed run between
                # turns. Crossing the client's position sent the turns still
                # waiting or in progress, but not the ones that ended.
                for turn_id in projection.ended_turns():
                    for frame in cursor.refresh(event, turn_id):
                        yield frame
                continue
            try:
                emitted = await queue_changed(event)
                for frame in cursor.send(event, emitted):
                    yield frame
            except Reset as reset:
                yield _reset(reset.reason)
                return
            continue
        run = event.run_id
        finished_turn = projection.finished_turn(run)
        for frame in cursor.refresh(event, finished_turn):
            yield frame
        if isinstance(event, RunDone):
            if cursor.has_all(event):
                # The store's end may be newer than the seed's turn, which the
                # replay still builds on.
                projection.mark_finished(run or "")
                continue
            if finished_turn is not None and cursor.stopped_in(event):
                for frame in cursor.resume_end(finished_turn):
                    yield frame
                continue
            async with connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn:
                # A refused answer's turn is the page's, which leaves it out.
                stored = await stored_turn(
                    conn,
                    thread_id,
                    auth_filters,
                    run or "",
                    projection.refused_turn(run or ""),
                )
            try:
                await guard.check_end(run or "", stored)
            except Reset as reset:
                yield _reset(reset.reason)
                return
            emitted = projection.run_finished(run or "", stored)
        else:
            emitted = []
            started = verdict.started
            if isinstance(event, RunStarted):
                # A start the seed already holds is replayed history.
                if (
                    started is None
                    and not cursor.in_seed(event)
                    and projection.answers_pending(event.started)
                ):
                    started = await get_run(event.started)
                emitted = await unanswered(event, started)
            emitted.extend(projection.apply(event, started))
        try:
            for frame in cursor.send(event, emitted):
                yield frame
        except Reset as reset:
            yield _reset(reset.reason)
            return
