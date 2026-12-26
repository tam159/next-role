"""Row <-> proto conversion and small SQL helpers shared by the servers
(Go: `assistantToProto`, `threadToProto`, `RunToProto`, `cronToProto`, `ExprAuthFilters`)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import grpc
import meteorjson
from google.protobuf.timestamp_pb2 import Timestamp
from psycopg.types.json import Jsonb

from server.grpc_common.conversion.config import config_from_proto, config_to_proto
from server.grpc_common.proto import core_api_pb2 as pb
from server.grpc_common.proto import enum_multitask_strategy_pb2 as ems
from server.grpc_common.proto import enum_run_status_pb2 as ers
from server.grpc_common.proto import enum_stream_mode_pb2 as esm
from server.grpc_common.proto import enum_thread_status_pb2 as ets

THREAD_STATUS = {
    "idle": ets.idle,
    "busy": ets.busy,
    "interrupted": ets.interrupted,
    "error": ets.error,
}
THREAD_STATUS_NAME = {v: k for k, v in THREAD_STATUS.items()}
RUN_STATUS = {
    "pending": ers.pending,
    "running": ers.running,
    "error": ers.error,
    "success": ers.success,
    "timeout": ers.timeout,
    "interrupted": ers.interrupted,
    "rollback": ers.rollback,
}
RUN_STATUS_NAME = {v: k for k, v in RUN_STATUS.items()}
MULTITASK = {
    "reject": ems.reject,
    "rollback": ems.rollback,
    "interrupt": ems.interrupt,
    "enqueue": ems.enqueue,
}
MULTITASK_NAME = {v: k for k, v in MULTITASK.items()}
STREAM_MODE = {
    "values": esm.values,
    "updates": esm.updates,
    "checkpoints": esm.checkpoints,
    "tasks": esm.tasks,
    "debug": esm.debug,
    "messages": esm.messages,
    "custom": esm.custom,
    "events": esm.events,
    "messages-tuple": esm.messages_tuple,
    "tools": esm.tools,
    "lifecycle": esm.lifecycle,
}
STREAM_MODE_NAME = {v: k for k, v in STREAM_MODE.items()}


async def abort(context, code: grpc.StatusCode, message: str):
    await context.abort(code, message)


async def invalid(context, message: str):
    """Validation errors carry a JSON detail the API turns into a 4xx body."""
    detail = {
        "code": "INVALID_INPUT",
        "error": "invalid_input",
        "message": f"invalid_input: {message}",
    }
    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, meteorjson.dumps(detail).decode())


async def not_found(context, what: str, ident: Any):
    await context.abort(grpc.StatusCode.NOT_FOUND, f"{what} {ident} not found")


def opt(msg, field: str, default=None):
    """Value of a proto3 `optional`/message field, or `default` when unset."""
    try:
        return getattr(msg, field) if msg.HasField(field) else default
    except ValueError:  # field without presence tracking
        value = getattr(msg, field)
        return value if value else default


def uid(msg, field: str) -> str | None:
    u = opt(msg, field)
    return u.value if u is not None and u.value else None


def new_uuid() -> str:
    return str(uuid.uuid4())


def dumps(obj: Any) -> bytes:
    return meteorjson.dumps(obj)


def loads(raw: bytes | None, default: Any = None) -> Any:
    if not raw:
        return {} if default is None else default
    return meteorjson.loads(raw)


def jsonb(obj: Any) -> Jsonb | None:
    """JSONB parameter; Python None becomes SQL NULL (not JSON `null`)."""
    if obj is None:
        return None
    return Jsonb(obj, dumps=lambda o: meteorjson.dumps(o).decode())


def ts(dt: datetime | None) -> Timestamp | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    t = Timestamp()
    t.FromDatetime(dt)
    return t


def from_ts(msg, field: str) -> datetime | None:
    t = opt(msg, field)
    return t.ToDatetime(tzinfo=timezone.utc) if t is not None else None


def config_dict(msg, field: str = "config") -> dict | None:
    c = opt(msg, field)
    if c is None:
        return None
    d = dict(config_from_proto(c))
    d.pop("callbacks", None)
    return {k: v for k, v in d.items() if v not in (None, {}, [])}


# -- auth filters -----------------------------------------------------------
def auth_filter_sql(filters, column: str = "metadata") -> tuple[str, list]:
    """Translate custom-auth filters into a predicate over a JSONB metadata column."""
    if not filters:
        return "(1=1)", []
    parts, params = [], []
    for f in filters:
        s, p = _one_filter(f, column)
        parts.append(s)
        params += p
    return "(" + " AND ".join(parts) + ")", params


def _filter_value(raw: str):
    """Filter values arrive as JSON text (`'"alice"'`, `'42'`; see the API's
    `ops._serialize_filter_value`).  Binding the raw text would compare against
    the *quoted* string and match nothing, so decode it first; anything that is
    not valid JSON is compared as the literal string."""
    try:
        return meteorjson.loads(raw)
    except meteorjson.JSONDecodeError:
        return raw


def _one_filter(f, column: str) -> tuple[str, list]:
    # Keys and values are always bound as parameters, never interpolated.
    kind = f.WhichOneof("filter") if "filter" in f.DESCRIPTOR.oneofs_by_name else None
    if kind is None:
        kind = next(
            (n for n in ("eq", "contains", "or_filter", "and_filter") if f.HasField(n)),
            None,
        )
    if kind == "eq":
        return f"({column} @> %s)", [jsonb({f.eq.key: _filter_value(f.eq.match)})]
    if kind == "contains":
        matches = [_filter_value(m) for m in f.contains.matches]
        return f"({column} -> %s @> %s)", [f.contains.key, jsonb(matches)]
    if kind in ("or_filter", "and_filter"):
        subs = [_one_filter(x, column) for x in getattr(f, kind).filters]
        if not subs:
            return "(1=1)", []
        joiner = " OR " if kind == "or_filter" else " AND "
        return "(" + joiner.join(s for s, _ in subs) + ")", [p for _, ps in subs for p in ps]
    return "(1=1)", []


# -- assistants ---------------------------------------------------------------
def _fill_assistant(a, row: dict) -> None:
    if row.get("config") is not None:
        cfg = config_to_proto(row["config"] or {})
        if cfg is not None:
            a.config.CopyFrom(cfg)
    # Always present, even when the column was not selected (the client json-decodes both).
    a.context_json = dumps(row.get("context") if row.get("context") is not None else {})
    a.metadata_json = dumps(row.get("metadata") or {})
    if row.get("name") is not None:
        a.name = row["name"]
    if row.get("description") is not None:
        a.description = row["description"]
    if row.get("created_at"):
        a.created_at.CopyFrom(ts(row["created_at"]))


def assistant_to_proto(row: dict) -> pb.Assistant:
    a = pb.Assistant(
        assistant_id=str(row["assistant_id"]),
        graph_id=row["graph_id"],
        version=row["version"],
    )
    _fill_assistant(a, row)
    if row.get("updated_at"):
        a.updated_at.CopyFrom(ts(row["updated_at"]))
    return a


def assistant_version_to_proto(row: dict) -> pb.AssistantVersion:
    v = pb.AssistantVersion(
        assistant_id=str(row["assistant_id"]),
        graph_id=row["graph_id"],
        version=row["version"],
    )
    _fill_assistant(v, row)
    return v


# -- threads ------------------------------------------------------------------
THREAD_FIELDS = ("metadata", "config", "values", "interrupts", "error")


def thread_to_proto(row: dict, fields: set[str] | None = None) -> pb.Thread:
    """`fields=None` returns everything; unselected JSON fields come back as `null`."""
    sel = set(THREAD_FIELDS) if fields is None else fields
    null = b"null"
    t = pb.Thread(
        thread_id=pb.UUID(value=str(row["thread_id"])),
        status=THREAD_STATUS.get(row.get("status") or "idle", ets.idle),
        metadata=pb.Fragment(value=dumps(row.get("metadata") or {}) if "metadata" in sel else null),
        config=pb.Fragment(value=dumps(row.get("config") or {}) if "config" in sel else null),
        values=pb.Fragment(value=dumps(row.get("values")) if "values" in sel else null),
    )
    if "error" in sel:
        err = row.get("error")
        t.error.CopyFrom(pb.Fragment(value=bytes(err) if err else null))
    else:
        t.error.CopyFrom(pb.Fragment(value=null))
    for name in ("created_at", "updated_at"):
        if row.get(name):
            getattr(t, name).CopyFrom(ts(row[name]))
    # Threads that never had their state written report their last update instead.
    if state_at := row.get("state_updated_at") or row.get("updated_at"):
        t.state_updated_at.CopyFrom(ts(state_at))
    if "interrupts" in sel:
        for task_id, items in (row.get("interrupts") or {}).items():
            entry = t.interrupts[task_id]
            for it in items or []:
                ip = entry.interrupts.add()
                if it.get("id") is not None:
                    ip.id = it["id"]
                ip.value = dumps(it.get("value"))
                if it.get("when") is not None:
                    ip.when = it["when"]
                if it.get("resumable") is not None:
                    ip.resumable = bool(it["resumable"])
                if it.get("ns"):
                    ip.ns.extend(it["ns"])
                if it.get("response_schema") is not None:
                    ip.response_schema = dumps(it["response_schema"])
    if row.get("priority") is not None:
        t.priority = row["priority"]
    if row.get("fairness_group") is not None:
        t.fairness_group = row["fairness_group"]
    if row.get("extracted") is not None:
        t.extracted_json = dumps(row["extracted"])
    return t


# -- runs ---------------------------------------------------------------------
def _interrupt_cfg(field, val) -> None:
    if val == "*":
        field.all = True
    elif isinstance(val, (list, tuple)):
        field.node_names.names.extend(list(val))


def run_kwargs_to_proto(d: dict) -> pb.RunKwargs:
    k = pb.RunKwargs()
    if d.get("config") is not None:
        cfg = config_to_proto(d["config"])
        if cfg is not None:
            # identity keys travel in dedicated fields, not in the free-form map
            for dedicated in ("run_id", "thread_id", "graph_id", "checkpoint_ns", "checkpoint_id"):
                cfg.extra_configurable_json.pop(dedicated, None)
            if graph_id := (d["config"].get("configurable") or {}).get("graph_id"):
                cfg.graph_id = graph_id
            k.config.CopyFrom(cfg)
        k.context_json = dumps(d.get("context") or {})
    for key, attr in (("input", "input_json"), ("command", "command_json")):
        if d.get(key) is not None:
            setattr(k, attr, dumps(d[key]))
    for mode in d.get("stream_mode") or []:
        if mode in STREAM_MODE:
            k.stream_mode.append(STREAM_MODE[mode])
    if d.get("interrupt_before") is not None:
        _interrupt_cfg(k.interrupt_before, d["interrupt_before"])
    if d.get("interrupt_after") is not None:
        _interrupt_cfg(k.interrupt_after, d["interrupt_after"])
    if d.get("webhook") is not None:
        k.webhook = d["webhook"]
    if d.get("feedback_keys"):
        k.feedback_keys.extend(d["feedback_keys"])
    for key in ("temporary", "subgraphs", "resumable", "checkpoint_during", "strict_resume"):
        if (
            key in ("temporary", "subgraphs", "resumable", "checkpoint_during")
            or d.get(key) is not None
        ):
            setattr(k, key, bool(d.get(key)))
    if d.get("durability") is not None:
        k.durability = d["durability"]
    return k


def run_to_proto(row: dict, fields: set[str] | None = None) -> pb.Run:
    full = fields is None
    r = pb.Run(
        run_id=pb.UUID(value=str(row["run_id"])),
        thread_id=pb.UUID(value=str(row["thread_id"])),
        assistant_id=pb.UUID(value=str(row["assistant_id"])),
        status=RUN_STATUS.get(row.get("status") or "pending", ers.pending),
        metadata=pb.Fragment(
            value=dumps((row.get("metadata") or {}) if full or "metadata" in fields else {}),
        ),
        kwargs=run_kwargs_to_proto((row.get("kwargs") or {}) if full or "kwargs" in fields else {}),
        multitask_strategy=MULTITASK.get(row.get("multitask_strategy") or "reject", ems.reject),
    )
    if row.get("created_at"):
        r.created_at.CopyFrom(ts(row["created_at"]))
    if row.get("updated_at"):
        r.updated_at.CopyFrom(ts(row["updated_at"]))
    if row.get("langsmith_session_name"):
        r.langsmith_session_name = row["langsmith_session_name"]
    if row.get("cancel_reason"):
        r.cancel_reason = row["cancel_reason"]
    if row.get("priority"):
        r.priority = row["priority"]
    r.refused_resume = bool(row.get("refused_resume"))
    return r


# -- crons --------------------------------------------------------------------
_PAYLOAD_KNOWN = {
    "assistant_id",
    "input",
    "context",
    "metadata",
    "webhook",
    "config",
    "interrupt_before",
    "interrupt_after",
    "multitask_strategy",
}


def cron_payload_to_dict(p: pb.CronPayload) -> dict:
    d: dict[str, Any] = {}
    if p.assistant_id:
        d["assistant_id"] = p.assistant_id
    if p.input_json:
        d["input"] = loads(p.input_json)
    if p.context_json:
        d["context"] = loads(p.context_json)
    if p.metadata_json:
        d["metadata"] = loads(p.metadata_json)
    if opt(p, "webhook") is not None:
        d["webhook"] = p.webhook
    if p.HasField("config"):
        d["config"] = config_dict(p) or {}
    for name in ("interrupt_before", "interrupt_after"):
        if p.HasField(name):
            f = getattr(p, name)
            d[name] = "*" if f.WhichOneof("config") == "all" else list(f.node_names.names)
    if opt(p, "multitask_strategy") is not None:
        d["multitask_strategy"] = MULTITASK_NAME.get(p.multitask_strategy, "reject")
    for key, raw in p.extra_json.items():
        d[key] = loads(raw)
    return d


def cron_payload_to_proto(d: dict) -> pb.CronPayload:
    p = pb.CronPayload()
    if d.get("assistant_id") is not None:
        p.assistant_id = str(d["assistant_id"])
    if d.get("input") is not None:
        p.input_json = dumps(d["input"])
    if d.get("context") is not None:
        p.context_json = dumps(d["context"])
    if d.get("metadata") is not None:
        p.metadata_json = dumps(d["metadata"])
    if d.get("webhook") is not None:
        p.webhook = d["webhook"]
    if d.get("config") is not None:
        cfg = config_to_proto(d["config"])
        if cfg is not None:
            p.config.CopyFrom(cfg)
    if d.get("interrupt_before") is not None:
        _interrupt_cfg(p.interrupt_before, d["interrupt_before"])
    if d.get("interrupt_after") is not None:
        _interrupt_cfg(p.interrupt_after, d["interrupt_after"])
    if d.get("multitask_strategy") in MULTITASK:
        p.multitask_strategy = MULTITASK[d["multitask_strategy"]]
    for key, val in d.items():
        if key not in _PAYLOAD_KNOWN:
            p.extra_json[key] = dumps(val)
    return p


def cron_to_proto(row: dict) -> pb.Cron:
    from server.grpc_common.proto import enum_cron_on_run_completed_pb2 as ecc

    c = pb.Cron(cron_id=pb.UUID(value=str(row["cron_id"])), schedule=row["schedule"])
    if row.get("assistant_id") is not None:
        c.assistant_id = str(row["assistant_id"])
    if row.get("thread_id") is not None:
        c.thread_id.CopyFrom(pb.UUID(value=str(row["thread_id"])))
    # Only meaningful for crons that create a fresh thread per run.
    if row.get("thread_id") is None and row.get("on_run_completed"):
        c.on_run_completed = ecc.keep if row["on_run_completed"] == "keep" else ecc.delete
    for name in ("end_time", "created_at", "updated_at", "next_run_date"):
        if row.get(name):
            getattr(c, name).CopyFrom(ts(row[name]))
    if "user_id" in row:
        c.user_id = row["user_id"] or ""
    if row.get("payload") is not None:
        c.payload.CopyFrom(cron_payload_to_proto(row["payload"] or {}))
    if "metadata" in row:
        c.metadata_json = dumps(row["metadata"] or {})
    if row.get("enabled") is not None:
        c.enabled = bool(row["enabled"])
    if row.get("timezone"):
        c.timezone = row["timezone"]
    return c
