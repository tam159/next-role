"""Unit tests for `show_ui`, the cards the career agent composes itself.

The model writes the components, so the interesting behavior is what the tool
refuses and how precisely it says why: the error text is what the model reads
to fix its next call. Cards that pass are also run through the agent server's
own A2UI validator, the other consumer of the payload.
"""

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from backend.agents.career_agent.a2ui import (
    BASIC_CATALOG_ID,
    MAX_COMPONENTS,
    UI_TOOL_NAME,
    check_components,
    seed_input_defaults,
    show_ui,
    ui_surface_id,
)

if TYPE_CHECKING:
    from types import ModuleType

_SERVER_A2UI = Path(__file__).parents[2] / "server" / "api" / "api" / "a2ui.py"


@pytest.fixture(scope="module")
def server_a2ui() -> ModuleType:
    """The agent server's A2UI validator, loaded without its package (see test_quiz.py)."""
    spec = importlib.util.spec_from_file_location("_server_a2ui_for_show_ui", _SERVER_A2UI)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _intake_form() -> list[dict[str, Any]]:
    """A small form of the kind the intake guidance asks for."""
    return [
        {"id": "root", "component": "Card", "child": "body"},
        {
            "id": "body",
            "component": "Column",
            "children": ["title", "role", "date", "focus", "notes", "submit"],
        },
        {"id": "title", "component": "Text", "variant": "h4", "text": "A few details"},
        {"id": "role", "component": "TextField", "label": "Role", "value": {"path": "/role"}},
        {
            "id": "date",
            "component": "DateTimeInput",
            "label": "Interview date",
            "enableDate": True,
            "value": {"path": "/date"},
        },
        {
            "id": "focus",
            "component": "ChoicePicker",
            "label": "Focus areas",
            "variant": "multipleSelection",
            "displayStyle": "chips",
            "options": [{"label": "System design", "value": "System design"}],
            "value": {"path": "/focus"},
        },
        {
            "id": "notes",
            "component": "TextField",
            "label": "Anything else?",
            "variant": "longText",
            "value": {"path": "/notes"},
        },
        {
            "id": "submit",
            "component": "Button",
            "variant": "primary",
            "child": "submit_label",
            "action": {
                "event": {
                    "name": "submit_intake",
                    "context": {"role": {"path": "/role"}, "focus": {"path": "/focus"}},
                },
            },
        },
        {"id": "submit_label", "component": "Text", "text": "Save"},
    ]


def _call(components: list[dict[str, Any]], data: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
    args: dict[str, Any] = {"components": components}
    if data is not None:
        args["data"] = data
    return show_ui.invoke({"type": "tool_call", "name": UI_TOOL_NAME, "id": "call_9", "args": args})


def _replace(components: list[dict[str, Any]], component_id: str, **changes: Any) -> None:  # noqa: ANN401
    for component in components:
        if component["id"] == component_id:
            component.update(changes)


def test_a_valid_card_is_shown_as_an_artifact(server_a2ui: ModuleType) -> None:
    message = _call(_intake_form(), {"role": "Staff Engineer"})

    assert message.content.startswith("The card is shown.")
    card = message.artifact
    server_a2ui.validate_payload(card, direction="server")
    surface_id = ui_surface_id("call_9")
    assert card[0]["createSurface"] == {"surfaceId": surface_id, "catalogId": BASIC_CATALOG_ID}
    assert card[1]["updateComponents"]["components"] == _intake_form()
    assert card[2]["updateDataModel"]["path"] == "/"


def test_unseeded_inputs_get_their_empty_value_and_seeded_ones_are_kept() -> None:
    data = seed_input_defaults(_intake_form(), {"role": "Staff Engineer"})

    assert data == {"role": "Staff Engineer", "date": "", "focus": [], "notes": ""}


def test_seeding_leaves_the_callers_data_and_template_paths_alone() -> None:
    components = [
        *_intake_form(),
        {"id": "item", "component": "CheckBox", "label": "x", "value": {"path": "keep"}},
        {"id": "level", "component": "Slider", "max": 5, "min": 1, "value": {"path": "/level"}},
    ]
    original = {"role": "x"}

    data = seed_input_defaults(components, original)

    assert original == {"role": "x"}
    assert "keep" not in data
    assert data["level"] == 1


def test_a_schema_error_names_the_component_and_the_field() -> None:
    components = _intake_form()
    _replace(components, "role", label={"pth": "/role"})

    (problem,) = check_components(components)

    assert problem.startswith("components[3] (TextField 'role').label: ")


def test_a_misspelled_property_is_reported() -> None:
    components = _intake_form()
    _replace(components, "role", valu={"path": "/role"})

    (problem,) = check_components(components)

    assert "'valu' was unexpected" in problem


def test_an_unknown_component_lists_the_catalog() -> None:
    components = _intake_form()
    _replace(components, "date", component="DatePicker")

    (problem,) = check_components(components)

    assert "unknown component 'DatePicker'" in problem
    assert "DateTimeInput" in problem


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda c: c.append({"id": "role", "component": "Divider"}), "'role' is used twice"),
        (lambda c: _replace(c, "root", id="top"), 'no component has id "root"'),
        (lambda c: _replace(c, "submit", child="nowhere"), "missing component 'nowhere'"),
        (
            lambda c: _replace(c, "body", children=["title", "body", "submit"]),
            "'body' contains itself",
        ),
        (
            lambda c: _replace(
                c,
                "submit",
                action={
                    "functionCall": {
                        "call": "openUrl",
                        "args": {"url": "https://example.com"},
                        "returnType": "void",
                    },
                },
            ),
            "no Button has an `action.event`",
        ),
    ],
)
def test_structural_problems_are_refused(mutate: Any, expected: str) -> None:  # noqa: ANN401
    components = _intake_form()
    mutate(components)

    problems = check_components(components)

    assert any(expected in problem for problem in problems), problems


def test_template_children_count_as_references() -> None:
    components = _intake_form()
    _replace(components, "body", children={"componentId": "row", "path": "/items"})
    components.append({"id": "row", "component": "Text", "text": {"path": "name"}})

    assert check_components(components) == []


def test_oversized_and_empty_cards_are_refused() -> None:
    too_many = [
        {"id": f"t{n}", "component": "Text", "text": "x"} for n in range(MAX_COMPONENTS + 1)
    ]

    assert "more than" in check_components(too_many)[0]
    assert check_components([]) == ["components is empty"]


def test_a_refused_card_reports_every_problem_and_shows_nothing() -> None:
    components = _intake_form()
    _replace(components, "role", valu="x")
    _replace(components, "date", component="DatePicker")

    message = _call(components)

    assert message.content.startswith("Error: the card was not shown.")
    assert message.content.count("\n- ") == 2
    assert message.artifact is None


def test_an_input_with_a_literal_value_is_refused() -> None:
    # Seen live: the model wrote `"value": ""` on a date input, which then never
    # recorded the date, so the button's required check could never pass.
    components = _intake_form()
    _replace(components, "date", value="")

    problems = check_components(components)

    assert any(
        problem.startswith("DateTimeInput 'date': `value` must be a binding like")
        for problem in problems
    ), problems


def test_a_context_path_nothing_writes_is_refused() -> None:
    components = _intake_form()
    _replace(
        components,
        "submit",
        action={"event": {"name": "submit_intake", "context": {"city": {"path": "/city"}}}},
    )

    (problem,) = check_components(components)

    assert problem == (
        "Button 'submit' context 'city' reads /city, which no input writes and `data` doesn't set"
    )


def test_a_context_path_set_only_in_data_is_allowed() -> None:
    components = _intake_form()
    _replace(
        components,
        "submit",
        action={"event": {"name": "submit_intake", "context": {"company": {"path": "/company"}}}},
    )

    assert check_components(components, {"company": "Acme"}) == []
