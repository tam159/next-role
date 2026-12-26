"""Unit tests for the practice-quiz card tool.

The card is A2UI v0.9 JSON read by two consumers: the chat frontend's A2UI
renderer and the agent server's A2A endpoint. The server ships a validator for
exactly that payload, so the tests run the tool's output through it.
"""

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from backend.agents.career_agent.quiz import (
    BASIC_CATALOG_ID,
    QUIZ_SUBMIT_ACTION,
    QUIZ_TOOL_NAME,
    build_quiz_messages,
    present_quiz,
    quiz_surface_id,
    validate_quiz,
)

if TYPE_CHECKING:
    from types import ModuleType

_SERVER_A2UI = Path(__file__).parents[2] / "server" / "api" / "api" / "a2ui.py"

OPTIONS = ["A write-ahead log", "Two-phase commit", "A bloom filter"]


@pytest.fixture(scope="module")
def server_a2ui() -> ModuleType:
    """The agent server's A2UI validator, loaded without its package.

    Importing `server.api.api` reads the whole server configuration; the
    validator module itself only needs its schema files.
    """
    spec = importlib.util.spec_from_file_location("_server_a2ui_under_test", _SERVER_A2UI)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call(**args: Any) -> tuple[str, Any]:  # noqa: ANN401
    """Invoke the tool as the agent does; return what the model and the UI each get."""
    message = present_quiz.invoke(
        {"type": "tool_call", "name": QUIZ_TOOL_NAME, "id": "call_1", "args": args},
    )
    return message.content, message.artifact


def _components(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in messages[1]["updateComponents"]["components"]}


def test_tool_returns_a2ui_the_server_accepts(server_a2ui: ModuleType) -> None:
    note, messages = _call(
        question="What makes a commit durable?",
        options=OPTIONS,
        topic="Storage",
    )

    # The model reads a short note; the card itself is the artifact.
    assert "shown" in note
    server_a2ui.validate_payload(messages, direction="server")
    assert [next(k for k in m if k != "version") for m in messages] == [
        "createSurface",
        "updateComponents",
        "updateDataModel",
    ]
    assert {m["version"] for m in messages} == {"v0.9"}


def test_surface_is_named_after_the_tool_call() -> None:
    _, messages = _call(question="Q?", options=OPTIONS)

    surface_id = quiz_surface_id("call_1")
    assert messages[0]["createSurface"] == {"surfaceId": surface_id, "catalogId": BASIC_CATALOG_ID}
    assert messages[1]["updateComponents"]["surfaceId"] == surface_id
    assert messages[2]["updateDataModel"] == {
        "surfaceId": surface_id,
        "path": "/answer",
        "value": [],
    }


def test_every_component_reference_resolves() -> None:
    components = _components(
        build_quiz_messages(surface_id="s", question="Q?", options=OPTIONS, topic="Storage"),
    )

    assert "root" in components
    referenced: list[str] = []
    for component in components.values():
        referenced.extend(component.get("children", []))
        if "child" in component:
            referenced.append(component["child"])
    assert set(referenced) <= set(components)
    # Everything except the root is reachable, so nothing is drawn nowhere.
    assert set(referenced) == set(components) - {"root"}


def test_options_use_their_text_as_value_and_bind_the_answer() -> None:
    components = _components(
        build_quiz_messages(surface_id="s", question="Q?", options=[" One ", "Two"]),
    )

    picker = components["options"]
    assert picker["options"] == [{"label": "One", "value": "One"}, {"label": "Two", "value": "Two"}]
    assert picker["variant"] == "mutuallyExclusive"
    assert picker["value"] == {"path": "/answer"}


def test_submit_sends_the_question_and_answer_and_needs_a_selection() -> None:
    components = _components(build_quiz_messages(surface_id="s", question="Q?", options=OPTIONS))

    submit = components["submit"]
    assert submit["action"] == {
        "event": {
            "name": QUIZ_SUBMIT_ACTION,
            "context": {"question": "Q?", "answer": {"path": "/answer"}},
        },
    }
    assert submit["checks"][0]["condition"] == {
        "call": "required",
        "args": {"value": {"path": "/answer"}},
    }


def test_topic_is_optional() -> None:
    without = _components(build_quiz_messages(surface_id="s", question="Q?", options=OPTIONS))
    with_topic = _components(
        build_quiz_messages(surface_id="s", question="Q?", options=OPTIONS, topic="Storage"),
    )

    assert "topic" not in without
    assert without["body"]["children"] == ["question", "options", "actions"]
    assert with_topic["topic"]["text"] == "Storage"
    assert with_topic["body"]["children"][0] == "topic"


def test_allow_multiple_switches_the_picker() -> None:
    components = _components(
        build_quiz_messages(surface_id="s", question="Q?", options=OPTIONS, allow_multiple=True),
    )

    assert components["options"]["variant"] == "multipleSelection"


@pytest.mark.parametrize(
    ("question", "options", "expected"),
    [
        ("  ", OPTIONS, "question is empty"),
        ("Q?", ["only one"], "between 2 and 6"),
        ("Q?", [str(n) for n in range(7)], "between 2 and 6"),
        ("Q?", ["a", " "], "an option is empty"),
        ("Q?", ["same", " same "], "identical"),
    ],
)
def test_unusable_quizzes_are_refused(question: str, options: list[str], expected: str) -> None:
    assert expected in (validate_quiz(question, options) or "")
    # The tool reports it as prose, which the card shows instead of a question.
    note, card = _call(question=question, options=options)
    assert note.startswith("Error: ")
    assert card is None


def test_valid_quiz_has_no_problem() -> None:
    assert validate_quiz("Q?", OPTIONS) is None
