"""The assistant graph of a harness deployment.

A harness deployment serves an agent program that isn't a LangGraph graph
(see ``server.api.harness``). It registers this graph, for its assistant
and schemas, with ``LANGSERVE_GRAPHS='{"agent": "server.api.harness.graph:graph"}'``.
Its runs never execute it: the worker hands them to the program.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import START, MessagesState, StateGraph

from server.api.graph import GRAPHS


def _agent(state: MessagesState) -> dict[str, Any]:
    raise RuntimeError("A harness graph's runs are handed to its agent program.")


graph = StateGraph(MessagesState).add_node("agent", _agent).add_edge(START, "agent").compile()
graph.is_harness = True


def is_harness_graph(graph_id: str | None) -> bool:
    """Whether the graph registered as ``graph_id`` is a harness's."""
    return bool(graph_id) and getattr(GRAPHS.get(graph_id), "is_harness", False)
