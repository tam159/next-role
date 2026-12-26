"""Reads of a thread's checkpoints for the transcript."""

from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING, Any

from server.api.grpc.ops import Threads
from server.api.grpc.ops.threads import empty_state_snapshot
from server.api.state import read_state, read_state_history
from server.api.transcript import convert
from server.grpc_common.checkpointer import GrpcCheckpointer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence

    from langchain_core.runnables import RunnableConfig
    from langgraph.pregel import Pregel
    from langgraph.types import StateSnapshot

MESSAGES = "messages"
# Stands for "no run": a checkpoint no run on the thread wrote or descends from.
NO_RUN = ""


def messages_of(snapshot: StateSnapshot | None) -> list[dict[str, Any]]:
    if snapshot is None or not isinstance(snapshot.values, dict):
        return []
    return [convert.as_dict(m) for m in snapshot.values.get(MESSAGES) or []]


def config_checkpoint_id(config: Mapping[str, Any] | None) -> str | None:
    """A config's checkpoint id as a string: some checkpointers give a UUID."""
    value = ((config or {}).get("configurable") or {}).get("checkpoint_id")
    return str(value) if value else None


def checkpoint_id(snapshot: StateSnapshot | None) -> str | None:
    return config_checkpoint_id(snapshot.config) if snapshot is not None else None


def interrupts_of(snapshot: StateSnapshot | None) -> list[dict[str, Any]]:
    return [
        i
        for task in (snapshot.tasks if snapshot is not None else ()) or ()
        for i in _task_interrupts(task)
    ]


def _task_interrupts(task: Any) -> list[dict[str, Any]]:
    return [
        intr if isinstance(intr, dict) else {"id": getattr(intr, "id", None), "value": intr.value}
        for intr in getattr(task, "interrupts", ()) or ()
    ]


class ThreadHistory:
    """Reads of a thread's checkpoints through one graph and checkpointer,
    built when the history opens. A history serves one page, so each
    checkpoint it reads is read once."""

    def __init__(self, graph: Pregel | None, thread_id: str) -> None:
        self.graph = graph
        self.thread_id = thread_id
        # (run, source, step) -> (channels loaded, its last checkpoint)
        self._last: dict[
            tuple[str, str | None, int | None],
            tuple[frozenset[str], StateSnapshot | None],
        ] = {}
        self._writers: dict[str, tuple[str, bool]] = {}

    @classmethod
    @asynccontextmanager
    async def open(cls, conn: Any, thread_id: str) -> AsyncIterator[ThreadHistory]:
        async with Threads.State.read_graph(
            conn,
            {"configurable": {"thread_id": thread_id}},
        ) as graph:
            yield cls(graph, thread_id)

    @property
    def reads_concurrently(self) -> bool:
        """Whether reads can overlap: the gRPC checkpointer holds no database
        connection that concurrent reads would share."""
        return isinstance(getattr(self.graph, "checkpointer", None), GrpcCheckpointer)

    def _config(self, checkpoint_id: str | None = None) -> RunnableConfig:
        configurable = {"thread_id": self.thread_id}
        if checkpoint_id:
            configurable["checkpoint_id"] = checkpoint_id
        return {"configurable": configurable}

    async def state(
        self,
        checkpoint_id: str | None = None,
        channels: list[str] | None = None,
    ) -> StateSnapshot:
        if self.graph is None:
            return empty_state_snapshot()
        return await read_state(
            self.graph,
            self._config(checkpoint_id),
            channels if channels is not None else [MESSAGES],
        )

    async def head(self) -> StateSnapshot:
        return await self.state()

    async def last_checkpoint(
        self,
        run_id: str,
        *,
        source: str | None = None,
        step: int | None = None,
        channels: Sequence[str] = (MESSAGES,),
    ) -> StateSnapshot | None:
        if self.graph is None:
            return None
        wanted = frozenset(channels)
        key = (run_id, source, step)
        cached = self._last.get(key)
        if cached is not None and wanted <= cached[0]:
            return cached[1]
        metadata: dict[str, Any] = {"run_id": run_id}
        if source:
            metadata["source"] = source
        if step is not None:
            metadata["step"] = step
        found = None
        history = read_state_history(
            self.graph,
            self._config(),
            channels,
            limit=1,
            filter=metadata,
        )
        async with aclosing(history) as snapshots:
            async for snapshot in snapshots:
                found = snapshot
                break
        self._last[key] = (wanted, found)
        return found

    async def writer(self, checkpoint_id: str) -> tuple[str, bool]:
        """The run that wrote a checkpoint, and whether it's that run's input.

        A checkpoint no run wrote (a state update) counts as its nearest
        ancestor's, and one with no run among its ancestors as ``NO_RUN``'s.
        """
        walked: list[str] = []
        current: str | None = checkpoint_id
        found = (NO_RUN, False)
        while current:
            if current in self._writers:
                found = self._writers[current]
                break
            walked.append(current)
            snapshot = await self.state(current, channels=[])
            metadata = snapshot.metadata or {}
            if run_id := metadata.get("run_id"):
                found = (str(run_id), metadata.get("source") == "input")
                break
            current = config_checkpoint_id(snapshot.parent_config)
        for walked_id in walked:
            self._writers[walked_id] = found
        return found

    async def has(self, checkpoint_id: str) -> bool:
        return (await self.state(checkpoint_id, channels=[])).created_at is not None

    async def descends(
        self,
        checkpoint_id: str,
        ancestor: str,
        limit: int,
    ) -> bool | None:
        """Whether ``ancestor`` is ``checkpoint_id`` or one of its parents.

        None when ``limit`` checkpoints are walked without an answer.
        """
        current: str | None = checkpoint_id
        for _ in range(limit):
            # Checkpoint ids sort by creation, so a parent is never newer.
            if current is None or current < ancestor:
                return False
            if current == ancestor:
                return True
            snapshot = await self.state(current, channels=[])
            current = config_checkpoint_id(snapshot.parent_config)
        return None

    async def is_tip(self, checkpoint_id: str, run_id: str) -> bool:
        """Whether a checkpoint is the newest one a run wrote, past its input."""
        snapshot = await self.last_checkpoint(run_id, channels=())
        if snapshot is None:
            return False
        source = (snapshot.metadata or {}).get("source")
        newest = config_checkpoint_id(snapshot.config)
        return newest == checkpoint_id and source != "input"
