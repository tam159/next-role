"""Opaque ``position`` and ``cursor`` values.

Both are base64url JSON that names its thread. A value comes back from the
client, so every field is checked, and the thread must be the one in the path.
The short keys are the wire format: a server reads values another version made.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException

MAX_ENCODED_LENGTH = 1024
POSITION_PREFIX = "p1_"
CURSOR_PREFIX = "c1_"
RESUME_CURSOR_PREFIX = "c2_"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Position:
    thread_id: str
    # The newest thread stream event the reader has, or None for none.
    stream_id: str | None
    # How many positioned records of that event the reader has; -1 for all.
    index: int
    # The head checkpoint when the position was made.
    head: str | None
    # For a position with no events, when it was made, in epoch milliseconds.
    read_at: int | None = None


@dataclass(frozen=True)
class Resume:
    """Where the previous page's walk of the run table stopped."""

    # When the cursor turn's first run was created; with ``Cursor.turn_id``,
    # where the run search continues.
    created_at: datetime
    # The head messages on either side of where the next, older turn's
    # messages end. None for the head's start or end.
    last_before: str | None
    first_after: str | None
    # Whether a turn on an earlier page holds head messages.
    held: bool
    # The run the walk skips to, and whether it skips that run too.
    skip_until: str | None
    skip_writer: bool
    # The checkpoint the cursor turn's first run was created from, and
    # whether that run was queued or running.
    fork: str | None
    active: bool


@dataclass(frozen=True)
class Cursor:
    thread_id: str
    # The run that started the oldest turn on the previous page.
    turn_id: str
    # None for a cursor that only names its turn: the next page walks the run
    # table from the newest run to it.
    resume: Resume | None = None


class _Payload(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, populate_by_name=True)

    version: Literal[1] = Field(
        default=1,
        validation_alias="v",
        serialization_alias="v",
    )
    thread_id: str = Field(validation_alias="t", serialization_alias="t")


class _PositionPayload(_Payload):
    stream_id: Annotated[str, Field(pattern=r"^\d{1,20}-\d{1,20}$")] | None = Field(
        validation_alias="s",
        serialization_alias="s",
    )
    index: int = Field(validation_alias="n", serialization_alias="n", ge=-1)
    head: UUID | None = Field(validation_alias="h", serialization_alias="h")
    read_at: int | None = Field(
        default=None,
        validation_alias="a",
        serialization_alias="a",
        ge=0,
    )


class _CursorPayload(_Payload):
    turn_id: UUID = Field(validation_alias="r", serialization_alias="r")


_MessageId = Annotated[str, Field(max_length=128)]
_RunIdOrEnd = Annotated[
    str,
    Field(pattern=r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$"),
]


class _ResumeCursorPayload(_CursorPayload):
    version: Literal[2] = Field(
        default=2,
        validation_alias="v",
        serialization_alias="v",
    )
    created_at: int = Field(validation_alias="c", serialization_alias="c")
    last_before: _MessageId | None = Field(
        validation_alias="b",
        serialization_alias="b",
    )
    first_after: _MessageId | None = Field(
        validation_alias="a",
        serialization_alias="a",
    )
    held: bool = Field(validation_alias="h", serialization_alias="h")
    # A run id, or "" for the walk's end.
    skip_until: _RunIdOrEnd | None = Field(
        validation_alias="s",
        serialization_alias="s",
    )
    skip_writer: bool = Field(validation_alias="w", serialization_alias="w")
    fork: Annotated[str, Field(max_length=64)] | None = Field(
        validation_alias="f",
        serialization_alias="f",
    )
    active: bool = Field(validation_alias="q", serialization_alias="q")


_P = TypeVar("_P", bound=_Payload)


def _encode(prefix: str, payload: _Payload) -> str:
    raw = base64.urlsafe_b64encode(payload.model_dump_json(by_alias=True).encode())
    return prefix + raw.rstrip(b"=").decode()


def _decode(prefix: str, value: str, model: type[_P], what: str, thread_id: str) -> _P:
    invalid = HTTPException(status_code=422, detail=f"Invalid {what}")
    if len(value) > MAX_ENCODED_LENGTH or not value.startswith(prefix):
        raise invalid
    body = value[len(prefix) :]
    try:
        payload = model.model_validate_json(
            base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)),
        )
    except (binascii.Error, ValueError, ValidationError) as exc:
        raise invalid from exc
    if payload.thread_id != thread_id:
        raise HTTPException(
            status_code=422,
            detail=f"The {what} belongs to another thread",
        )
    return payload


def encode_position(position: Position) -> str:
    return _encode(
        POSITION_PREFIX,
        _PositionPayload(
            thread_id=position.thread_id,
            stream_id=position.stream_id,
            index=position.index,
            head=UUID(position.head) if position.head else None,
            read_at=position.read_at,
        ),
    )


def decode_position(value: str, thread_id: str) -> Position:
    payload = _decode(POSITION_PREFIX, value, _PositionPayload, "position", thread_id)
    return Position(
        thread_id=thread_id,
        stream_id=payload.stream_id,
        index=payload.index,
        head=str(payload.head) if payload.head else None,
        read_at=payload.read_at,
    )


def encode_cursor(cursor: Cursor) -> str:
    """A cursor whose resume doesn't fit the wire format or its length limit,
    such as one with long message ids, names only its turn."""
    resume = cursor.resume
    if resume is not None:
        created_at = resume.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        try:
            payload = _ResumeCursorPayload(
                thread_id=cursor.thread_id,
                turn_id=UUID(cursor.turn_id),
                created_at=(created_at - _EPOCH) // timedelta(microseconds=1),
                last_before=resume.last_before,
                first_after=resume.first_after,
                held=resume.held,
                skip_until=resume.skip_until,
                skip_writer=resume.skip_writer,
                fork=resume.fork,
                active=resume.active,
            )
        except ValidationError:
            payload = None
        if payload is not None:
            encoded = _encode(RESUME_CURSOR_PREFIX, payload)
            if len(encoded) <= MAX_ENCODED_LENGTH:
                return encoded
    return _encode(
        CURSOR_PREFIX,
        _CursorPayload(thread_id=cursor.thread_id, turn_id=UUID(cursor.turn_id)),
    )


def decode_cursor(value: str, thread_id: str) -> Cursor:
    if not value.startswith(RESUME_CURSOR_PREFIX):
        payload = _decode(CURSOR_PREFIX, value, _CursorPayload, "cursor", thread_id)
        return Cursor(thread_id=thread_id, turn_id=str(payload.turn_id))
    resumed = _decode(
        RESUME_CURSOR_PREFIX,
        value,
        _ResumeCursorPayload,
        "cursor",
        thread_id,
    )
    try:
        created_at = _EPOCH + timedelta(microseconds=resumed.created_at)
    except OverflowError as exc:
        raise HTTPException(status_code=422, detail="Invalid cursor") from exc
    return Cursor(
        thread_id=thread_id,
        turn_id=str(resumed.turn_id),
        resume=Resume(
            created_at=created_at,
            last_before=resumed.last_before,
            first_after=resumed.first_after,
            held=resumed.held,
            skip_until=resumed.skip_until,
            skip_writer=resumed.skip_writer,
            fork=resumed.fork,
            active=resumed.active,
        ),
    )
