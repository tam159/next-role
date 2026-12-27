"""A subagent's time is saved with its result, for the card to show after a reload."""

from types import SimpleNamespace
from typing import Any

import pytest
from backend.agents import subagent_timing
from backend.agents.subagent_timing import SubagentTimingMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.errors import GraphInterrupt
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from pydantic import Field


@pytest.fixture
def clock(monkeypatch) -> SimpleNamespace:
    now = SimpleNamespace(value=100.0)
    monkeypatch.setattr(subagent_timing.time, "monotonic", lambda: now.value)
    return now


def _request(name: str = "task") -> Any:  # noqa: ANN401
    return SimpleNamespace(tool_call={"name": name, "id": "call-1", "args": {}})


def _answer() -> Command:
    artifact = {"checkpoint_ns": "tools:1"}
    message = ToolMessage("Report ready.", tool_call_id="call-1", artifact=artifact)
    return Command(update={"messages": [message], "files": {"/a.md": "x"}})


async def test_the_time_joins_what_deepagents_keeps_with_the_result(clock) -> None:
    async def subagent(_: object) -> Command:
        clock.value += 68.4
        return _answer()

    result = await SubagentTimingMiddleware().awrap_tool_call(_request(), subagent)

    message = result.update["messages"][0]
    assert message.artifact == {"checkpoint_ns": "tools:1", "duration_ms": 68_400}
    assert message.content == "Report ready."
    assert result.update["files"] == {"/a.md": "x"}


async def test_a_pause_for_approval_counts_from_the_first_start(clock) -> None:
    middleware = SubagentTimingMiddleware()

    async def pauses(_: object) -> Command:
        clock.value += 10
        raise GraphInterrupt

    async def finishes(_: object) -> Command:
        clock.value += 5
        return _answer()

    with pytest.raises(GraphInterrupt):
        await middleware.awrap_tool_call(_request(), pauses)
    clock.value += 30  # the user decides
    result = await middleware.awrap_tool_call(_request(), finishes)

    assert result.update["messages"][0].artifact["duration_ms"] == 45_000


async def test_other_tools_and_plain_errors_pass_through() -> None:
    middleware = SubagentTimingMiddleware()
    plain = ToolMessage("ok", tool_call_id="call-1")

    async def tool(_: object) -> ToolMessage:
        return plain

    async def fails(_: object) -> Command:
        msg = "boom"
        raise ValueError(msg)

    assert await middleware.awrap_tool_call(_request("read_file"), tool) is plain
    with pytest.raises(ValueError, match="boom"):
        await middleware.awrap_tool_call(_request(), fails)


class _Script(BaseChatModel):
    """Main agent and subagent share it: delegate, answer, wrap up."""

    replies: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=list(tools), **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


@pytest.mark.parametrize("agent", ["career", "analytics"])
async def test_both_agents_save_the_time(monkeypatch, agent) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    from backend.agents.analytics_agent.agents import build_analytics_agent
    from backend.agents.career_agent.agents import build_career_agent

    args = {"subagent_type": "general-purpose", "description": "Look it up"}
    call = {"name": "task", "id": "call-1", "args": args}
    replies = [AIMessage("", tool_calls=[call]), AIMessage("Found it."), AIMessage("Done.")]
    build = {"career": build_career_agent, "analytics": build_analytics_agent}[agent]
    graph = build(model=_Script(replies=replies), store=InMemoryStore())

    state = await graph.ainvoke({"messages": [HumanMessage("Go")]})

    result = next(m for m in state["messages"] if isinstance(m, ToolMessage))
    assert result.content == "Found it."
    assert result.artifact["duration_ms"] >= 0
