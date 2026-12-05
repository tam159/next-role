"""Cards the career agent composes itself, drawn with A2UI v0.9.

A2UI is a declarative UI protocol: the agent describes a surface as a flat
list of components from a catalog plus a data model, and the client draws it
with its own native components. `show_ui` lets the model write that list
directly, so the card fits the conversation — an intake form that asks only
what the documents don't already answer, a checklist of the edits this
research report suggests — instead of one hand-built card per anticipated
question.

The model writes only the components and the initial data. This module adds
the protocol envelopes, fills in empty values for unseeded inputs, and checks
the result against the basic catalog's JSON schema and for broken references
before anything reaches the user, returning precise errors the model can fix.

The tool returns the A2UI messages as its artifact and a one-line note as its
content: the model already wrote the card in its call, so reading it back
would only cost tokens. The frontend (`frontend/src/app/lib/a2ui.ts`) renders
the artifact, and the user's answer comes back as an ordinary chat message.
"""

import json
from pathlib import Path
from typing import Annotated, Any

import jsonschema_rs
from langchain_core.tools import InjectedToolCallId, tool

A2UI_VERSION = "v0.9"

UI_TOOL_NAME = "show_ui"

MAX_COMPONENTS = 80

_CATALOG_DIR = Path(__file__).parent / "a2ui_catalog"
_CATALOG: dict[str, Any] = json.loads((_CATALOG_DIR / "basic_catalog.json").read_text())
_COMMON_TYPES: dict[str, Any] = json.loads((_CATALOG_DIR / "common_types.json").read_text())

# The id the A2UI renderers register their built-in components under.
BASIC_CATALOG_ID: str = _CATALOG["catalogId"]

# common_types.json reaches back into the catalog through a relative
# `catalog.json` reference, which resolves against its own base URI.
_REGISTRY = jsonschema_rs.Registry(
    [
        (_CATALOG["$id"], _CATALOG),
        (_COMMON_TYPES["$id"], _COMMON_TYPES),
        ("https://a2ui.org/specification/v0_9/catalog.json", _CATALOG),
    ],
)

# One validator per component type, so an error names the type's own problem
# rather than "matched none of the 18 types".
_VALIDATORS = {
    name: jsonschema_rs.validator_for(
        {"$ref": f"{_CATALOG['$id']}#/components/{name}"},
        registry=_REGISTRY,
    )
    for name in _CATALOG["components"]
}

# Components the user types or clicks an answer into.
_INPUT_COMPONENTS = frozenset({"TextField", "CheckBox", "ChoicePicker", "Slider", "DateTimeInput"})

# The empty value each input starts with when the model seeds nothing.
_INPUT_DEFAULTS: dict[str, Any] = {
    "TextField": "",
    "CheckBox": False,
    "ChoicePicker": [],
    "DateTimeInput": "",
}


def ui_surface_id(tool_call_id: str) -> str:
    """Name the surface after the call that made it, so two cards never collide."""
    return f"ui-{tool_call_id}"


def surface_messages(
    surface_id: str,
    components: list[dict[str, Any]],
    data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Wrap a component list and its data in the A2UI messages that draw them."""
    messages: list[dict[str, Any]] = [
        {
            "version": A2UI_VERSION,
            "createSurface": {"surfaceId": surface_id, "catalogId": BASIC_CATALOG_ID},
        },
        {
            "version": A2UI_VERSION,
            "updateComponents": {"surfaceId": surface_id, "components": components},
        },
    ]
    if data:
        messages.append(
            {
                "version": A2UI_VERSION,
                "updateDataModel": {"surfaceId": surface_id, "path": "/", "value": data},
            },
        )
    return messages


def _child_ids(component: dict[str, Any]) -> list[str]:
    """Every component id this component refers to."""
    ids = [
        component[key]
        for key in ("child", "trigger", "content")
        if isinstance(component.get(key), str)
    ]
    children = component.get("children")
    if isinstance(children, list):
        ids.extend(child for child in children if isinstance(child, str))
    elif isinstance(children, dict) and isinstance(children.get("componentId"), str):
        ids.append(children["componentId"])
    ids.extend(
        tab["child"]
        for tab in component.get("tabs") or []
        if isinstance(tab, dict) and isinstance(tab.get("child"), str)
    )
    return ids


def _schema_problem(index: int, component: dict[str, Any]) -> str | None:
    """Why a component doesn't match its catalog entry, or None when it does."""
    label = f"components[{index}]"
    if not isinstance(component, dict):
        return f"{label} is not an object"
    kind = component.get("component")
    if kind not in _VALIDATORS:
        return f"{label} has unknown component {kind!r}; use one of: {', '.join(_VALIDATORS)}"
    errors = list(_VALIDATORS[kind].iter_errors(component))
    if not errors:
        return None
    # A bad value also fails `unevaluatedProperties` for every sibling key;
    # the value's own error is the useful one.
    errors.sort(key=lambda error: error.kind.name == "unevaluatedProperties")
    error = errors[0]
    where = "/".join(str(part) for part in error.instance_path)
    at = f".{where}" if where else ""
    return f"{label} ({kind} {component.get('id')!r}){at}: {error.message}"


def _reference_problems(by_id: dict[str, dict[str, Any]]) -> list[str]:
    """List a missing root and every reference to an id that doesn't exist."""
    problems = [] if "root" in by_id else ['no component has id "root"']
    problems.extend(
        f"{component_id!r} refers to missing component {child!r}"
        for component_id, component in by_id.items()
        for child in _child_ids(component)
        if child not in by_id
    )
    return problems


def _cycle(by_id: dict[str, dict[str, Any]]) -> str | None:
    """Describe a component that contains itself, or None when the tree is a tree."""
    visiting: set[str] = set()
    done: set[str] = set()

    def walk(node: str) -> str | None:
        visiting.add(node)
        for child in _child_ids(by_id[node]):
            if child in visiting:
                return f"{node!r} contains itself through {child!r}"
            if child not in done and (cycle := walk(child)):
                return cycle
        visiting.discard(node)
        done.add(node)
        return None

    return walk("root")


def _structure_problems(components: list[dict[str, Any]]) -> list[str]:
    """Find duplicate ids, dangling references, cycles, and a card with no way to answer."""
    by_id: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for component in components:
        if component["id"] in by_id:
            problems.append(f"id {component['id']!r} is used twice")
        by_id[component["id"]] = component
    problems.extend(_reference_problems(by_id))
    if problems:
        # A cycle walk needs every reference to resolve.
        return problems
    if cycle := _cycle(by_id):
        problems.append(cycle)
    if not any(
        component["component"] == "Button" and "event" in component.get("action", {})
        for component in components
    ):
        problems.append(
            "no Button has an `action.event`, so the user cannot answer; for output "
            "that needs no answer, write text instead",
        )
    return problems


def _is_binding(value: object) -> bool:
    return isinstance(value, dict) and isinstance(value.get("path"), str)


def _binding_problems(components: list[dict[str, Any]], data: dict[str, Any]) -> list[str]:
    """Find inputs that can't record an answer, and answers no input records.

    Both leave a form that looks fine but sends nothing back: an input with a
    literal `value` never writes to the data model, and a button context that
    reads a path nothing writes always sends an empty answer.
    """
    problems: list[str] = []
    written: set[str] = set()
    for component in components:
        if component["component"] not in _INPUT_COMPONENTS:
            continue
        if _is_binding(component.get("value")):
            written.add(component["value"]["path"])
        else:
            problems.append(
                f"{component['component']} {component['id']!r}: `value` must be a binding like "
                f'{{"path": "/{component["id"]}"}}, not a literal, or what the user enters is '
                "never recorded; put a starting value in `data` at that path",
            )
    for component in components:
        event = (
            component.get("action", {}).get("event") if component["component"] == "Button" else None
        )
        for key, value in ((event or {}).get("context") or {}).items():
            path = value["path"] if _is_binding(value) else None
            if path and path.startswith("/") and path not in written and not _has_path(data, path):
                problems.append(
                    f"Button {component['id']!r} context {key!r} reads {path}, which no input "
                    "writes and `data` doesn't set",
                )
    return problems


def check_components(
    components: list[dict[str, Any]],
    data: dict[str, Any] | None = None,
) -> list[str]:
    """Return every reason this component list can't be shown (empty when it can)."""
    if not components:
        return ["components is empty"]
    if len(components) > MAX_COMPONENTS:
        return [f"{len(components)} components is more than {MAX_COMPONENTS}; split the card"]
    schema_problems = [
        problem
        for index, component in enumerate(components)
        if (problem := _schema_problem(index, component))
    ]
    # Later checks read `id` and `component`, which only hold once every
    # component matched its schema.
    return (
        schema_problems
        or _structure_problems(components)
        or _binding_problems(components, data or {})
    )


def _pointer_parts(path: str) -> list[str]:
    return [part.replace("~1", "/").replace("~0", "~") for part in path.split("/")[1:]]


def _has_path(data: dict[str, Any], path: str) -> bool:
    node: Any = data
    for part in _pointer_parts(path):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False
    return True


def _set_path(data: dict[str, Any], path: str, value: object) -> None:
    *parents, leaf = _pointer_parts(path)
    node = data
    for part in parents:
        child = node.get(part)
        if not isinstance(child, dict):
            # Only plain object paths are seeded; anything else is left for
            # the renderer to report.
            return
        node = child
    node[leaf] = value


def seed_input_defaults(
    components: list[dict[str, Any]],
    data: dict[str, Any] | None,
) -> dict[str, Any]:
    """Give every input bound to an unseeded absolute path its empty value.

    A ChoicePicker over a missing path has nothing to toggle, and a slider has
    no position, so the model would otherwise have to seed every field itself.
    Paths inside list templates (no leading "/") belong to the item and are
    left alone.
    """
    seeded = json.loads(json.dumps(data or {}))
    for component in components:
        kind = component["component"]
        binding = component.get("value")
        if not isinstance(binding, dict) or not isinstance(binding.get("path"), str):
            continue
        path = binding["path"]
        if not path.startswith("/") or path == "/" or _has_path(seeded, path):
            continue
        if kind == "Slider":
            _set_path(seeded, path, component.get("min", 0))
        elif kind in _INPUT_DEFAULTS:
            _set_path(seeded, path, _INPUT_DEFAULTS[kind])
    return seeded


@tool(UI_TOOL_NAME, response_format="content_and_artifact")
# D417: the docstring is the model-facing tool description, and `tool_call_id`
# is injected by the runtime — the model never sees or passes it.
def show_ui(  # noqa: D417
    components: list[dict[str, Any]],
    tool_call_id: Annotated[str, InjectedToolCallId],
    data: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]] | None]:
    """Show the user an interactive card you compose, and wait for their answer.

    Use it instead of a list of questions whenever you need several inputs at
    once (a form), a pick among options you generated, or approval of proposed
    changes (a checklist). Compose it from what you know: ask only what the
    documents and conversation don't already answer, prefill what you inferred
    through `data`, and take options from the documents. Don't use it for
    output that needs no answer; write that as text.

    After calling, end your turn without restating the card. The answer arrives
    as the user's next message: the pressed button's event name, then one
    "Key: value" line per entry of that event's `context`.

    `components` is a flat list. Each has a unique `id` and a `component` type,
    and refers to others by id. Exactly one has id "root" (usually a Card).
    Types, required props first:
    - Card: child (one id). Column, Row: children (ids); justify, align. Divider.
    - List: children as ids, or as a template {"componentId": id, "path": "/items"}
      drawn once per item of a data array; inside it, paths without a leading
      "/" are relative to the item.
    - Text: text; variant h1-h5 | caption | body. Only body renders Markdown.
    - TextField: label; value; variant shortText | longText | number.
    - ChoicePicker: options [{"label", "value"}]; value (string array); variant
      mutuallyExclusive | multipleSelection; displayStyle checkbox | chips; label.
    - CheckBox: label, value (boolean). Slider: value, max; min, label.
      DateTimeInput: value (ISO string); enableDate, enableTime, label.
    - Button: child (a Text id), action {"event": {"name", "context"}};
      variant primary | default | borderless.
    - Tabs: tabs [{"title", "child"}]. Image, Icon, Modal also exist.

    Any text prop is a literal or a binding {"path": "/pointer"} into the data
    model. An input's `value` must always be a binding to its own path (a
    literal can't change); put starting values in `data` at that path. List the
    same paths in the submit button's event context so the answers come back,
    e.g. "value": {"path": "/role"} and "context": {"role": {"path": "/role"}}.
    Unseeded inputs start empty.
    To require an answer, give the button `checks`: [{"condition": {"call":
    "required", "args": {"value": {"path": "/role"}}}, "message": "..."}]; it
    stays disabled until every check passes.

    Args:
        components: The card's components, as described above.
        data: Initial data model: prefilled answers, and arrays for templates.

    Returns:
        A note that the card is shown, or `Error: ...` listing what to fix.

    """
    problems = check_components(components, data)
    if problems:
        return "Error: the card was not shown.\n- " + "\n- ".join(problems), None
    messages = surface_messages(
        ui_surface_id(tool_call_id),
        components,
        seed_input_defaults(components, data),
    )
    return (
        "The card is shown. End your turn now; the user's answers arrive as their next message.",
        messages,
    )
