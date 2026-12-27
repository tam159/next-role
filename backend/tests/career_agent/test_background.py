"""Research in the background: off by default, and the same subagent when it's on."""

import json

import pytest
from backend.agents.career_agent import background
from deepagents.middleware.async_subagents import AsyncSubAgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.store.memory import InMemoryStore
from pydantic import Field

GRAPHS = json.dumps({"career_agent": "a.py:g", background.RESEARCH_GRAPH_ID: "a.py:r"})


class _RecordingModel(BaseChatModel):
    """Keep each request's system message and tools, and answer with plain text."""

    systems: list = Field(default_factory=list)
    tools: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "recording-fake"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=list(tools), **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.systems.append(messages[0].text)
        self.tools.append({t.name: t.description for t in kwargs.get("tools") or []})
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


@pytest.fixture(autouse=True)
def _env(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.delenv("CAREER_AGENT_BACKGROUND_RESEARCH", raising=False)
    monkeypatch.delenv("LANGSERVE_GRAPHS", raising=False)


def _ask(build, **kwargs) -> tuple[str, dict[str, str]]:
    """Return the system message and the tools the model gets."""
    model = _RecordingModel()
    build(model=model, store=InMemoryStore(), **kwargs).invoke({"messages": [HumanMessage("hi")]})
    return model.systems[0], model.tools[0]


@pytest.mark.parametrize(
    ("value", "graphs", "enabled"),
    [
        (None, GRAPHS, False),
        ("", GRAPHS, False),
        ("false", GRAPHS, False),
        ("true", GRAPHS, True),
        # Launches would fail without the graph, so research stays in the chat.
        ("true", None, False),
        ("true", '{"career_agent": "a.py:g"}', False),
        ("true", "not json", False),
    ],
)
def test_needs_both_the_setting_and_the_graph(monkeypatch, value, graphs, enabled) -> None:
    if value is not None:
        monkeypatch.setenv("CAREER_AGENT_BACKGROUND_RESEARCH", value)
    if graphs is not None:
        monkeypatch.setenv("LANGSERVE_GRAPHS", graphs)
    assert background.background_research_enabled() is enabled


def test_off_leaves_the_main_agent_as_it_was() -> None:
    from backend.agents.career_agent.agents import build_career_agent

    system, tools = _ask(build_career_agent)

    assert "hiring-recon" in tools["task"]
    assert not [name for name in tools if "async_task" in name]
    assert "# Background research" not in system


def test_on_moves_only_the_research_out_of_task() -> None:
    from backend.agents.career_agent.agents import build_career_agent

    system, tools = _ask(build_career_agent, background_research=True)

    assert "- hiring-recon:" in tools["start_async_task"]
    assert "- hiring-recon:" not in tools["task"]
    assert "resume-tailor" in tools["task"]
    assert "interview-coach" in tools["task"]
    # Read after the procedures it changes, before the user's own preferences.
    assert system.index("# Career-agent procedures") < system.index("# Background research")


def test_background_agent_is_the_subagent_from_the_yaml() -> None:
    from backend.agents.career_agent.agents import (
        _load_subagent_specs,
        build_background_research_agent,
    )

    spec = next(s for s in _load_subagent_specs() if s["name"] == background.RESEARCH_SUBAGENT)
    system, tools = _ask(build_background_research_agent)

    assert system.startswith(spec["system_prompt"].strip()[:80])
    assert {"web_search", "web_extract", "list_files", "write_file"} <= set(tools)
    # Not the main agent's tools, nor more subagents.
    assert not {"task", "parse_document", "show_ui", "write_todos"} & set(tools)


def test_background_agent_counts_as_a_subagent_for_model_choices() -> None:
    from backend.agents.career_agent.agents import build_background_research_agent

    graph = build_background_research_agent(model=_RecordingModel())

    metadata = (graph.config or {})["metadata"]
    assert metadata["lc_agent_name"] == background.RESEARCH_SUBAGENT


def test_background_agent_never_sees_the_shell(with_shell) -> None:
    with_shell("backend.agents.career_agent.agents")
    from backend.agents.career_agent.agents import (
        build_background_research_agent,
        build_career_agent,
    )

    assert "execute" in _ask(build_career_agent)[1]
    assert "execute" not in _ask(build_background_research_agent)[1]


def test_only_deep_agents_can_wake_the_agent_that_started_them() -> None:
    from backend.agents.career_agent.agents import (
        build_background_research_agent,
        build_career_agent,
    )

    background_nodes = set(build_background_research_agent(model=_RecordingModel()).nodes)
    assert "_ParentNotifierMiddleware.after_agent" in background_nodes
    main_nodes = set(build_career_agent(model=_RecordingModel(), background_research=True).nodes)
    assert f"{AsyncSubAgentMiddleware.__name__}.before_model" in main_nodes
