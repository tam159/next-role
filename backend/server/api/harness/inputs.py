"""Turns a run into the inbox items a harness program takes.

A run with ``input`` is one ``message`` item; a run with ``command.resume``
is one ``decision`` item per pending interrupt it answers. See
``deployment-runtime/PROTOCOL.md``, "Inbox items".
"""

from __future__ import annotations

from typing import Any

from server.api.harness.projection import message_id


class InvalidRunInput(ValueError):
    """The run's input or resume can't be given to the program."""


def _image(part: dict[str, Any]) -> dict[str, Any]:
    if part.get("type") == "image_url":
        url = part.get("image_url")
        url = url.get("url") if isinstance(url, dict) else url
    elif part.get("source_type") == "base64":
        return {
            "type": "image",
            "base64": part.get("data"),
            "mime_type": part.get("mime_type"),
        }
    elif part.get("base64"):
        return {
            "type": "image",
            "base64": part["base64"],
            "mime_type": part.get("mime_type"),
        }
    else:
        url = part.get("url")
    if not isinstance(url, str):
        raise InvalidRunInput("An image part needs a URL or base64 data.")
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        mime_type, _, encoding = header[len("data:") :].partition(";")
        if encoding != "base64":
            raise InvalidRunInput("A data URL image must be base64.")
        return {"type": "image", "base64": data, "mime_type": mime_type}
    if not url.startswith(("http://", "https://")):
        raise InvalidRunInput("An image URL must be http(s) or a data URL.")
    return {"type": "image", "url": url}


def _content(content: Any) -> str | list[dict[str, Any]]:
    """A message's content as the protocol takes it: a string, or text and image parts."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise InvalidRunInput(
            "A message's content must be a string or a list of parts.",
        )
    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append({"type": "text", "text": part.get("text") or ""})
        elif isinstance(part, dict) and part.get("type") in ("image", "image_url"):
            parts.append(_image(part))
        else:
            kind = part.get("type") if isinstance(part, dict) else type(part).__name__
            raise InvalidRunInput(f"A message part of type {kind!r} isn't supported.")
    if all(p["type"] == "text" for p in parts):
        return "".join(p["text"] for p in parts)
    return parts


def input_messages(run_id: str, run_input: Any) -> list[dict[str, Any]]:
    """The run's input as the thread's human messages."""
    raw = run_input.get("messages") if isinstance(run_input, dict) else None
    if not isinstance(raw, list) or not raw:
        raise InvalidRunInput('A harness run takes {"messages": [...]} as its input.')
    messages = []
    for i, m in enumerate(raw):
        if isinstance(m, str):
            m = {"role": "user", "content": m}
        if not isinstance(m, dict) or (m.get("role") or m.get("type")) not in (
            "user",
            "human",
        ):
            raise InvalidRunInput(
                "A harness run's input messages must come from the user.",
            )
        messages.append(
            {
                "type": "human",
                "id": str(m.get("id") or message_id(run_id, i)),
                "content": _content(m.get("content", "")),
            },
        )
    return messages


def message_item(
    run_id: str,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any] | None,
    user_id: str | None,
) -> dict[str, Any]:
    """The ``message`` inbox item for a run. ``origin`` comes from the server, never the request."""
    origin: dict[str, Any] = {"type": "api"}
    if user_id:
        origin["user_id"] = user_id
    item: dict[str, Any] = {
        "type": "message",
        "id": run_id,
        "content": [{"role": "user", "content": m["content"]} for m in messages],
        "origin": origin,
    }
    if metadata:
        item["metadata"] = metadata
    return item


_APPROVE = {"approve", "approved", "accept", "yes", "y"}


def approves(answer: Any) -> bool:
    """Whether a resume value approves the call it answers."""
    if isinstance(answer, bool):
        return answer
    if isinstance(answer, str):
        return answer.strip().lower() in _APPROVE
    if isinstance(answer, dict):
        for key in ("approved", "decision", "type"):
            if key in answer:
                return approves(answer[key])
    return False


def decision_items(
    run_id: str,
    resume: Any,
    interrupts: list[dict[str, Any]],
    user_id: str | None,
) -> list[dict[str, Any]]:
    """The ``decision`` items a run's ``command.resume`` makes.

    ``resume`` answers interrupts by id, or is one answer for the only
    pending interrupt.
    """
    pending = [i["id"] for i in interrupts]
    if not pending:
        raise InvalidRunInput("The thread has no pending interrupt to resume.")
    if isinstance(resume, dict) and any(i in resume for i in pending):
        missing = [i for i in pending if i not in resume]
        if missing:
            raise InvalidRunInput(f"The resume doesn't answer interrupts {missing}.")
        answers = {i: resume[i] for i in pending}
    elif len(pending) == 1:
        answers = {pending[0]: resume}
    else:
        raise InvalidRunInput(
            f"The thread has {len(pending)} pending interrupts; resume with a value for each id.",
        )
    origin: dict[str, Any] = {"type": "api"}
    if user_id:
        origin["user_id"] = user_id
    return [
        {
            "type": "decision",
            "id": run_id,
            "interrupt_id": interrupt_id,
            "approved": approves(answer),
            "origin": origin,
        }
        for interrupt_id, answer in answers.items()
    ]
