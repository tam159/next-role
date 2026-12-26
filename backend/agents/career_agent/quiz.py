"""Practice-quiz card for the career agent, emitted as A2UI v0.9.

The model passes only the question and its options. This module builds the
whole A2UI surface from them, so the model never writes a component tree: a
tree is large, easy to get subtly wrong, and identical for every question.

This is the fixed-schema counterpart of `show_ui` (`a2ui.py`): the layout of a
quiz question never changes, so it lives in code and the model sends only
data. Like `show_ui`, the A2UI messages are the tool's artifact, which the
chat frontend renders (`frontend/src/app/lib/a2ui.ts`), while the model reads
a one-line note.

The user's pick comes back as an ordinary chat message, not as a tool result or
an interrupt resume, so the conversation reads the same with or without the
card and the model needs no special handling for the reply.
"""

from typing import Annotated, Any

from backend.agents.career_agent.a2ui import A2UI_VERSION, BASIC_CATALOG_ID
from langchain_core.tools import InjectedToolCallId, tool

# Mirrored in frontend/src/app/lib/a2ui.ts.
QUIZ_TOOL_NAME = "present_quiz"
QUIZ_SUBMIT_ACTION = "submit_quiz_answer"

MIN_OPTIONS = 2
MAX_OPTIONS = 6

# Where the card keeps the user's selection until they submit it.
_ANSWER_PATH = "/answer"


def quiz_surface_id(tool_call_id: str) -> str:
    """Name the surface after the call that made it, so two quizzes never collide."""
    return f"quiz-{tool_call_id}"


def validate_quiz(question: str, options: list[str]) -> str | None:
    """Return why this quiz can't be shown, or None when it can."""
    if not question.strip():
        return "the question is empty"
    cleaned = [option.strip() for option in options]
    if not MIN_OPTIONS <= len(cleaned) <= MAX_OPTIONS:
        return f"give between {MIN_OPTIONS} and {MAX_OPTIONS} options, got {len(cleaned)}"
    if any(not option for option in cleaned):
        return "an option is empty"
    # The option text doubles as its value, so duplicates would be one choice.
    if len(set(cleaned)) != len(cleaned):
        return "two options are identical"
    return None


def build_quiz_messages(
    *,
    surface_id: str,
    question: str,
    options: list[str],
    topic: str = "",
    allow_multiple: bool = False,
) -> list[dict[str, Any]]:
    """Build the A2UI v0.9 messages that draw one quiz question.

    A card holding an optional topic line, the question, the options, and a
    submit button that stays disabled until something is selected. Submitting
    sends the `submit_quiz_answer` event with the question and the selection.
    """
    question = question.strip()
    topic = topic.strip()
    answer_binding = {"path": _ANSWER_PATH}

    body = ["question", "options", "actions"]
    components: list[dict[str, Any]] = [
        {"id": "root", "component": "Card", "child": "body"},
        {"id": "body", "component": "Column", "children": body},
        # Body text, not a heading variant: only body text is rendered as
        # Markdown, and questions routinely carry code.
        {"id": "question", "component": "Text", "text": question},
        {
            "id": "options",
            "component": "ChoicePicker",
            "variant": "multipleSelection" if allow_multiple else "mutuallyExclusive",
            "options": [{"label": option.strip(), "value": option.strip()} for option in options],
            "value": answer_binding,
        },
        {"id": "actions", "component": "Row", "justify": "end", "children": ["submit"]},
        {
            "id": "submit",
            "component": "Button",
            "variant": "primary",
            "child": "submit_label",
            "checks": [
                {
                    "condition": {"call": "required", "args": {"value": answer_binding}},
                    "message": "Pick an answer first",
                },
            ],
            "action": {
                "event": {
                    "name": QUIZ_SUBMIT_ACTION,
                    "context": {"question": question, "answer": answer_binding},
                },
            },
        },
        {"id": "submit_label", "component": "Text", "text": "Submit answer"},
    ]
    if topic:
        body.insert(0, "topic")
        components.append({"id": "topic", "component": "Text", "variant": "caption", "text": topic})

    return [
        {
            "version": A2UI_VERSION,
            "createSurface": {"surfaceId": surface_id, "catalogId": BASIC_CATALOG_ID},
        },
        {
            "version": A2UI_VERSION,
            "updateComponents": {"surfaceId": surface_id, "components": components},
        },
        {
            "version": A2UI_VERSION,
            "updateDataModel": {"surfaceId": surface_id, "path": _ANSWER_PATH, "value": []},
        },
    ]


@tool(QUIZ_TOOL_NAME, response_format="content_and_artifact")
# D417: the docstring is the model-facing tool description, and `tool_call_id`
# is injected by the runtime — the model never sees or passes it.
def present_quiz(  # noqa: D417
    question: str,
    options: list[str],
    tool_call_id: Annotated[str, InjectedToolCallId],
    topic: str = "",
    allow_multiple: bool = False,  # noqa: FBT001, FBT002
) -> tuple[str, list[dict[str, Any]] | None]:
    """Show the user one multiple-choice practice question as a clickable card.

    Use this when the user wants to be quizzed or to practise for the interview
    (technical knowledge, the company, the role), instead of writing the options
    out as text. The card is the question: do not repeat the question or the
    options in your reply. Ask ONE question per call, then end your turn and
    wait. The user's choice arrives as their next message; tell them whether it
    was right and why, then offer the next question.

    Args:
        question: The question. Markdown is rendered, so put code in backticks
            or a fenced block.
        options: Between 2 and 6 distinct answer choices, as plain text. Do not
            prefix them with letters or numbers, and do not mark the right one.
        topic: Optional short label shown above the question, e.g. "System design".
        allow_multiple: True when more than one option can be correct.

    Returns:
        A note that the question is shown, or `Error: ...` when it could not be.

    """
    problem = validate_quiz(question, options)
    if problem:
        return f"Error: {problem}.", None
    messages = build_quiz_messages(
        surface_id=quiz_surface_id(tool_call_id),
        question=question,
        options=options,
        topic=topic,
        allow_multiple=allow_multiple,
    )
    return "The question is shown. End your turn and wait for the user's answer.", messages
