import asyncio
import re
import uuid
from base64 import b64encode
from collections import deque
from collections.abc import Callable, Mapping
from datetime import timedelta, timezone
from decimal import Decimal
from ipaddress import (
    IPv4Address,
    IPv4Interface,
    IPv4Network,
    IPv6Address,
    IPv6Interface,
    IPv6Network,
)
from itertools import pairwise
from pathlib import Path
from re import Pattern
from typing import Any, Literal, NamedTuple, cast, overload
from zoneinfo import ZoneInfo

import cloudpickle
import meteorjson
import structlog
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import (
    EmptyInputError,
    GraphBubbleUp,
    InvalidUpdateError,
    TaskNotFound,
)
from langgraph.types import Send
from starlette.exceptions import HTTPException

from server.api.errors import UserInterrupt, unknown_interrupt_error

logger = structlog.stdlib.get_logger(__name__)

HIDDEN_ERROR_MESSAGE = "An internal error occurred"


class Fragment(NamedTuple):
    buf: bytes


def fragment_loads(data: bytes) -> Fragment:
    return Fragment(data)


def decimal_encoder(dec_value: Decimal) -> int | float:
    """
    Encodes a Decimal as int of there's no exponent, otherwise float

    This is useful when we use ConstrainedDecimal to represent Numeric(x,0)
    where a integer (but not int typed) is used. Encoding this as a float
    results in failed round-tripping between encode and parse.
    Our Id type is a prime example of this.

    >>> decimal_encoder(Decimal("1.0"))
    1.0

    >>> decimal_encoder(Decimal("1"))
    1
    """
    if (
        # maps to float('nan') / float('inf') / float('-inf')
        not dec_value.is_finite()
        # or regular float
        or cast("int", dec_value.as_tuple().exponent) < 0
    ):
        return float(dec_value)
    return int(dec_value)


def default(obj):
    # Only need to handle types that meteorjson doesn't serialize by default
    if isinstance(obj, Fragment):
        return meteorjson.Fragment(obj.buf)
    if isinstance(obj, Send):
        return {"node": obj.node, "args": obj.arg}
    if not isinstance(obj, type):
        if (model_dump := getattr(obj, "model_dump", None)) is not None and callable(
            model_dump,
        ):
            return model_dump()
        if (dict_fn := getattr(obj, "dict", None)) is not None and callable(dict_fn):
            return dict_fn()
        if (asdict := getattr(obj, "_asdict", None)) is not None and callable(asdict):
            return asdict()
    if isinstance(obj, BaseException):
        if refusal := unknown_interrupt_error(obj):
            return refusal
        if isinstance(
            obj,
            (
                # Python builtins
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
                RecursionError,
                TimeoutError,
                # LangGraph DSL errors (GraphRecursionError ⊂ RecursionError,
                # GraphInterrupt/ParentCommand ⊂ GraphBubbleUp)
                InvalidUpdateError,
                GraphBubbleUp,
                EmptyInputError,
                TaskNotFound,
                # HTTP errors (e.g. auth failures during streaming)
                HTTPException,
                # Run cancellation; message is a fixed server string plus ids, never user input
                UserInterrupt,
            ),
        ):
            return {"error": type(obj).__name__, "message": str(obj)}
        return {"error": type(obj).__name__, "message": HIDDEN_ERROR_MESSAGE}
    elif isinstance(obj, (set, frozenset, deque)):
        return list(obj)
    elif isinstance(obj, (timezone, ZoneInfo)):
        return obj.tzname(None)
    elif isinstance(obj, timedelta):
        return obj.total_seconds()
    elif isinstance(obj, Decimal):
        return decimal_encoder(obj)
    elif isinstance(
        obj,
        (
            uuid.UUID,
            IPv4Address,
            IPv4Interface,
            IPv4Network,
            IPv6Address,
            IPv6Interface,
            IPv6Network,
            Path,
        ),
    ):
        return str(obj)
    elif isinstance(obj, Pattern):
        return obj.pattern
    elif isinstance(obj, bytes | bytearray):
        return b64encode(obj).decode()
    return None


_option = meteorjson.OPT_SERIALIZE_NUMPY | meteorjson.OPT_NON_STR_KEYS

_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _replace_surr(s: str) -> str:
    return s if _SURROGATE_RE.search(s) is None else _SURROGATE_RE.sub("?", s)


def _sanitise(o: Any) -> Any:
    if isinstance(o, str):
        return _replace_surr(o)
    if isinstance(o, Mapping):
        return {_sanitise(k): _sanitise(v) for k, v in o.items()}
    if isinstance(o, list | tuple | set):
        if (
            isinstance(o, tuple)
            and hasattr(o, "_asdict")
            and callable(o._asdict)
            and hasattr(o, "_fields")
            and isinstance(o._fields, tuple)
        ):  # named tuple
            return {f: _sanitise(ov) for f, ov in zip(o._fields, o, strict=True)}
        ctor = list if isinstance(o, list) else type(o)
        return ctor(_sanitise(x) for x in o)
    return o


def json_dumpb(obj) -> bytes:
    try:
        dumped = meteorjson.dumps(obj, default=default, option=_option)
    except TypeError as e:
        if "surrogates not allowed" not in str(e):
            raise
        dumped = meteorjson.dumps(_sanitise(obj), default=default, option=_option)
    if rb"\u0000" not in dumped:
        return dumped  # fast path — no null bytes
    # Replace with U+FFFD (replacement character) instead of stripping,
    # so that "key\x00" becomes "key\uFFFD" rather than "key" — preventing
    # a poisoned key from projecting onto a legitimate one.
    parts = dumped.split(rb"\u0000")
    out = [parts[0]]
    for before, after in pairwise(parts):
        # After an odd run of backslashes, \u0000 is the text "\u0000" (its
        # backslash escaped), not a NUL character.
        backslashes = len(before) - len(before.rstrip(b"\\"))
        out.append(rb"\u0000" if backslashes % 2 else rb"\ufffd")
        out.append(after)
    return b"".join(out)


def json_loads(content: bytes | Fragment | dict) -> Any:
    if isinstance(content, Fragment):
        content = content.buf
    if isinstance(content, dict):
        return content
    return meteorjson.loads(content)


@overload
def json_dumpb_optional(obj: None) -> None: ...


@overload
def json_dumpb_optional(obj: Any) -> bytes: ...


def json_dumpb_optional(obj: Any | None) -> bytes | None:
    if obj is None:
        return
    return json_dumpb(obj)


def json_loads_optional(content: bytes | None) -> Any | None:
    if content is None:
        return
    return json_loads(content)


# Do not use. meteorjson holds the GIL the entire time it's running anyway.
async def ajson_loads(content: bytes | Fragment) -> Any:
    return await asyncio.to_thread(json_loads, content)


class Serializer(JsonPlusSerializer):
    def __init__(
        self,
        __unpack_ext_hook__: Callable[[int, bytes], Any] | None = None,
        pickle_fallback: bool | None = None,
    ):
        from server.api.config import SERDE, USE_PICKLE_FALLBACK  # noqa: PLC0415

        allowed_json_modules: list[tuple[str, ...]] | Literal[True] | None = None
        if SERDE and "allowed_json_modules" in SERDE:
            allowed_ = SERDE["allowed_json_modules"]
            if allowed_ is True:
                allowed_json_modules = True
            elif allowed_ is None:
                allowed_json_modules = None
            else:
                allowed_json_modules = [tuple(x) for x in allowed_]
        if pickle_fallback is None:
            pickle_fallback = USE_PICKLE_FALLBACK

        super().__init__(
            allowed_json_modules=allowed_json_modules,
            __unpack_ext_hook__=__unpack_ext_hook__,
        )
        self.pickle_fallback = pickle_fallback

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        try:
            return super().dumps_typed(obj)
        except TypeError:
            return "pickle", cloudpickle.dumps(obj)

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        if data[0] == "pickle":
            if not self.pickle_fallback:
                raise ValueError(
                    "Pickle fallback is disabled. Cannot deserialize pickled object.",
                )
            try:
                return cloudpickle.loads(data[1])
            except Exception as e:
                logger.warning(
                    "Failed to unpickle object, replacing w None",
                    exc_info=e,
                )
                return None
        try:
            return super().loads_typed(data)
        except Exception:
            if data[0] == "json":
                logger.exception(
                    "Heads up! There was a deserialization error of an item stored using 'json'-type serialization."
                    ' For security reasons, starting in langgraph-api version 0.5.0, we no longer serialize objects using the "json" type.'
                    " If you would like to retain the ability to deserialize old checkpoints saved in this format, "
                    'please set the "allowed_json_modules" option in your langgraph.json configuration to add the'
                    " necessary module and type paths to an allow-list to be deserialized. You can alkso retain the"
                    ' ability to insecurely deserialize custom types by setting it to "true".',
                )
            raise
