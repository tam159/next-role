"""Checkpoint persistence (Go: internal/persistence/checkpoint, `postgresCheckpointer`).

The big change from 0.10.0: the Python server no longer writes checkpoints to
Postgres itself.  `GrpcCheckpointer` sends Put/PutWrites/GetTuple/List here and
this process owns the three tables:

    checkpoints        one row per checkpoint; `checkpoint` JSONB holds versions and
                       *inline* primitive channel values (None/bool/int/float/str)
    checkpoint_blobs   every other channel value, keyed (thread, ns, channel, version)
                       -- a value is written once and shared by all checkpoints
                       whose `channel_versions` still point at that version
    checkpoint_writes  pending writes of tasks of an in-progress superstep

Values arrive already serialized by the client (`msgpack`, `json`, `null`, ...);
the server never needs the user's classes, it only peeks at the msgpack type
byte to decide "inline primitive or blob".
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import meteorjson
import ormsgpack
from langgraph.checkpoint.base import writes_sort_key
from langgraph.checkpoint.postgres.base import BasePostgresSaver

from server.core_server import db
from server.core_server.convert import jsonb
from server.grpc_common.conversion.config import config_from_proto
from server.grpc_common.proto import checkpointer_pb2 as cpb
from server.grpc_common.proto import engine_common_pb2 as epb

# Keys of `configurable` that are per-request and never persisted in metadata.
TRANSIENT_KEYS = frozenset(
    {
        "langgraph_auth_user",
        "langgraph_request_id",
        "langgraph_auth_user_id",
        "langgraph_auth_permissions",
    },
)
# A state update (source="update") must not claim the identity of the run that last wrote.
UPDATE_EXCLUDED_KEYS = frozenset({"run_id", "run_attempt", "user_id", "assistant_id"})
# Reserved channels get fixed negative indexes so retries overwrite instead of append.
WRITES_IDX = {"__error__": -1, "__scheduled__": -2, "__interrupt__": -3, "__resume__": -4}
_SOURCE = {1: "loop", 2: "input", 3: "update", 4: "fork"}
_SOURCE_PB = {v: k for k, v in _SOURCE.items()}
_NOT_EXTRAS = frozenset({"source", "step", "parents", "run_id", "checkpoint_id", "checkpoint_ns"})

SELECT = """
SELECT thread_id, checkpoint, checkpoint_ns, checkpoint_id, parent_checkpoint_id, metadata,
    (SELECT array_agg(array[bl.channel::bytea, bl.type::bytea, bl.blob, bl.version::bytea])
       FROM jsonb_each_text(NULLIF(checkpoint -> 'channel_versions', 'null'::jsonb))
       INNER JOIN checkpoint_blobs bl
           ON bl.thread_id = checkpoints.thread_id AND bl.checkpoint_ns = checkpoints.checkpoint_ns
          AND bl.channel = jsonb_each_text.key AND bl.version = jsonb_each_text.value
    ) AS channel_values,
    (SELECT array_agg(array[cw.task_id::text::bytea, cw.channel::bytea, cw.type::bytea, cw.blob,
                            cw.idx::text::bytea, convert_to(cw.task_path, 'UTF8')])
       FROM checkpoint_writes cw
      WHERE cw.thread_id = checkpoints.thread_id AND cw.checkpoint_ns = checkpoints.checkpoint_ns
        AND cw.checkpoint_id = checkpoints.checkpoint_id
    ) AS pending_writes
FROM checkpoints
"""


def _msgpack_is_primitive(data: bytes) -> bool:
    if not data:
        return False
    b = data[0]
    return (
        b <= 0x7F
        or b >= 0xE0
        or 0xA0 <= b <= 0xBF  # fixint, negative fixint, fixstr
        or b in (0xC0, 0xC2, 0xC3, 0xCA, 0xCB)
        or 0xCC <= b <= 0xD3
        or 0xD9 <= b <= 0xDB
    )


def _typed(value: epb.ChannelValue) -> tuple[str, bytes] | None:
    """ChannelValue -> (type, blob) as stored; None when the value is `missing`."""
    kind = value.WhichOneof("val")
    if kind == "serialized_value":
        return value.serialized_value.encoding, bytes(value.serialized_value.value)
    if kind == "sends":
        # Send packets travel as structured proto; store them the way the Python
        # saver did (msgpack ext) so any reader can load them.
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
        from langgraph.types import Send

        serde = JsonPlusSerializer()
        sends = [
            Send(s.node, serde.loads_typed((s.arg.encoding, bytes(s.arg.value))))
            for s in value.sends.sends
        ]
        t, b = serde.dumps_typed(sends[0] if len(sends) == 1 else sends)
        return t, bytes(b)
    if kind is None:
        return "null", b""
    return None


def _inline(typed: tuple[str, bytes]) -> tuple[bool, Any]:
    t, b = typed
    if t in ("null", "empty"):
        return True, None
    if t == "msgpack" and _msgpack_is_primitive(b):
        return True, ormsgpack.unpackb(b)
    if t == "json":
        try:
            v = meteorjson.loads(b)
        except meteorjson.JSONDecodeError:
            return False, None
        if v is None or isinstance(v, (str, int, float, bool)):
            return True, v
    return False, None


def _channel_value(t: str, blob: bytes | None) -> epb.ChannelValue:
    return epb.ChannelValue(
        serialized_value=epb.SerializedValue(encoding=t, value=bytes(blob or b"")),
    )


def build_metadata(config_pb: epb.EngineRunnableConfig, meta_pb: epb.CheckpointMetadata) -> dict:
    """What goes into `checkpoints.metadata`: searchable identity of the writer."""
    config = config_from_proto(config_pb)
    source = _SOURCE.get(meta_pb.source)
    is_update = source == "update"

    def ok(k: str) -> bool:
        return k not in TRANSIENT_KEYS and not (is_update and k in UPDATE_EXCLUDED_KEYS)

    out: dict[str, Any] = {
        k: v
        for k, v in (config.get("configurable") or {}).items()
        if not k.startswith("__")
        and ok(k)
        and (v is None or isinstance(v, (str, int, float, bool)))
    }
    out.update({k: v for k, v in (config.get("metadata") or {}).items() if ok(k)})
    out["step"] = meta_pb.step
    out["parents"] = dict(meta_pb.parents) or None
    if source:
        out["source"] = source
    for k, raw in meta_pb.extras.items():
        if k not in TRANSIENT_KEYS:
            out[k] = meteorjson.loads(raw)
    if meta_pb.HasField("run_id") and not is_update:
        out.setdefault("run_id", meta_pb.run_id)
    return out


async def put(request) -> dict:
    cfg, cp = request.config, request.checkpoint
    thread_id, ns = cfg.thread_id, cfg.checkpoint_ns
    parent_id = cfg.checkpoint_id if cfg.HasField("checkpoint_id") and cfg.checkpoint_id else None
    run_id = (cfg.server_run_id if cfg.HasField("server_run_id") else None) or (
        cfg.run_id if cfg.HasField("run_id") else None
    )
    new_versions = dict(request.new_versions)
    inline: dict[str, Any] = {}
    blobs: list[tuple] = []
    for channel, value in cp.channel_values.items():
        typed = _typed(value)
        if typed is None:
            continue
        is_inline, v = _inline(typed)
        if is_inline:
            inline[channel] = v
        elif channel in new_versions:  # unchanged channels already have their blob
            blobs.append((thread_id, ns, channel, str(new_versions[channel]), typed[0], typed[1]))
    doc = {
        "v": cp.v,
        "id": cp.id,
        "ts": cp.ts,
        **({"channel_values": inline} if inline else {}),
        "channel_versions": dict(cp.channel_versions),
        "versions_seen": {node: dict(v.channel_versions) for node, v in cp.versions_seen.items()},
        "updated_channels": list(cp.updated_channels) or None,
    }
    metadata = build_metadata(cfg, request.metadata)
    if request.metadata.source == _SOURCE_PB["update"]:
        run_id = None  # a manual state update belongs to no run (and survives DeleteForRuns)
    async with db.tx() as c:
        if blobs:
            async with c.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (thread_id, checkpoint_ns, channel, version) DO NOTHING",
                    blobs,
                )
        await db.execute(
            "INSERT INTO checkpoints (run_id, thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, checkpoint, metadata) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id) "
            "DO UPDATE SET checkpoint = EXCLUDED.checkpoint, metadata = EXCLUDED.metadata",
            (run_id, thread_id, ns, cp.id, parent_id, jsonb(doc), jsonb(metadata)),
            c=c,
        )
    return {"thread_id": thread_id, "checkpoint_ns": ns, "checkpoint_id": cp.id}


async def put_writes(request) -> None:
    cfg = request.config
    rows = []
    for i, w in enumerate(request.writes):
        typed = _typed(w.value) or ("null", b"")
        rows.append(
            (
                cfg.thread_id,
                cfg.checkpoint_ns,
                cfg.checkpoint_id,
                request.task_id,
                WRITES_IDX.get(w.channel, i),
                w.channel,
                typed[0],
                typed[1],
                request.task_path or "",
            ),
        )
    if not rows:
        return
    async with db.conn() as c, c.cursor() as cur:
        await cur.executemany(
            "INSERT INTO checkpoint_writes (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob, task_path) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (thread_id, checkpoint_ns, checkpoint_id, task_id, idx) "
            "DO UPDATE SET blob = EXCLUDED.blob WHERE checkpoint_writes.channel = EXCLUDED.channel "
            "AND checkpoint_writes.type = EXCLUDED.type",
            rows,
        )


def row_to_tuple(row: dict, channels: set[str] | None = None) -> epb.CheckpointTuple:
    doc = row["checkpoint"] or {}
    tid, ns, cid = str(row["thread_id"]), row["checkpoint_ns"], str(row["checkpoint_id"])
    cp = epb.Checkpoint(v=doc.get("v") or 1, id=doc.get("id") or cid, ts=doc.get("ts") or "")
    for k, v in (doc.get("channel_versions") or {}).items():
        cp.channel_versions[k] = str(v)
    for node, seen in (doc.get("versions_seen") or {}).items():
        entry = cp.versions_seen[node]
        for k, v in (seen or {}).items():
            entry.channel_versions[k] = str(v)
    if doc.get("updated_channels"):
        cp.updated_channels.extend(doc["updated_channels"])
    for k, v in (doc.get("channel_values") or {}).items():
        if channels is None or k in channels:
            cp.channel_values[k].CopyFrom(_channel_value("json", meteorjson.dumps(v)))
    for item in row.get("channel_values") or []:
        channel, t, blob = bytes(item[0]).decode(), bytes(item[1]).decode(), item[2]
        if t != "empty" and (channels is None or channel in channels):
            cp.channel_values[channel].CopyFrom(_channel_value(t, blob))

    meta = row["metadata"] or {}
    m = epb.CheckpointMetadata(
        source=_SOURCE_PB.get(meta.get("source"), 0),
        step=meta.get("step", -1),
    )
    for k, v in (meta.get("parents") or {}).items():
        m.parents[k] = v
    if meta.get("run_id"):
        m.run_id = str(meta["run_id"])
    for k, v in meta.items():
        if k not in _NOT_EXTRAS:
            m.extras[k] = meteorjson.dumps(v)

    out = epb.CheckpointTuple(
        config=epb.EngineRunnableConfig(thread_id=tid, checkpoint_ns=ns, checkpoint_id=cid),
        checkpoint=cp,
        metadata=m,
    )
    if row.get("parent_checkpoint_id"):
        out.parent_config.CopyFrom(
            epb.EngineRunnableConfig(
                thread_id=tid,
                checkpoint_ns=ns,
                checkpoint_id=str(row["parent_checkpoint_id"]),
            ),
        )
    writes = []
    for item in row.get("pending_writes") or []:
        writes.append(
            (
                bytes(item[5] or b"").decode(),
                bytes(item[0]).decode(),
                int(bytes(item[4]).decode()),
                bytes(item[1]).decode(),
                bytes(item[2]).decode(),
                item[3],
            ),
        )
    for _path, task_id, _idx, channel, t, blob in sorted(writes, key=lambda w: (w[0], w[1], w[2])):
        out.pending_writes.append(
            epb.PendingWrite(task_id=task_id, channel=channel, value=_channel_value(t, blob)),
        )
    return out


async def get_tuple(request) -> epb.CheckpointTuple | None:
    cfg = request.config
    where, params = ["checkpoint_ns = %s", "thread_id = %s"], [cfg.checkpoint_ns, cfg.thread_id]
    if cfg.HasField("checkpoint_id") and cfg.checkpoint_id:
        where.append("checkpoint_id = %s")
        params.append(cfg.checkpoint_id)
    row = await db.fetchrow(
        f"{SELECT} WHERE {' AND '.join(where)} ORDER BY checkpoint_id DESC LIMIT 1",
        params,
    )
    return row_to_tuple(row, set(request.channels) or None) if row else None


async def list_tuples(request) -> list[epb.CheckpointTuple]:
    where, params = [], []
    if request.HasField("config"):
        cfg = request.config
        where.append("thread_id = %s")
        params.append(cfg.thread_id)
        if cfg.HasField("checkpoint_ns"):
            where.append("checkpoint_ns = %s")
            params.append(cfg.checkpoint_ns)
        if cfg.HasField("checkpoint_id") and cfg.checkpoint_id:
            where.append("checkpoint_id = %s")
            params.append(cfg.checkpoint_id)
    if request.filter_json and (flt := meteorjson.loads(request.filter_json)):
        where.append("metadata @> %s")
        params.append(jsonb(flt))
    if request.HasField("before") and request.before.checkpoint_id:
        where.append("checkpoint_id < %s")
        params.append(request.before.checkpoint_id)
    sql = (
        SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY checkpoint_id DESC"
    )
    if request.HasField("limit") and request.limit > 0:
        sql += " LIMIT %s"
        params.append(request.limit)
    channels = set(request.channels) or None
    return [row_to_tuple(r, channels) for r in await db.fetch(sql, params)]


# -- DeltaChannel history -------------------------------------------------------
# A DeltaChannel (deepagents uses one for `messages` and `files`) does not store
# its full value at every checkpoint: most checkpoints carry only the pending
# writes that changed it, and every Nth one a full snapshot.  To rebuild the
# value at a target checkpoint the reader needs, per channel:
#
#   seed    the nearest ancestor's stored value (a snapshot blob, or an inline
#           primitive), if any;
#   chain   every write to the channel on the ancestors between that seed and
#           the target, oldest first.
#
# Without this RPC the client falls back to one GetTuple per ancestor -- tens
# to hundreds of round trips per state read.  Here it is two queries:
#
#   WALK    a paged, metadata-only scan from the target down: per checkpoint and
#           channel, the recorded version, whether a blob exists at that exact
#           version, and the inline value.  No blob bytes.
#   FETCH   one UNION ALL pulling exactly the chain writes and the seed blobs.
#
# The walk state machine itself is langgraph-checkpoint-postgres's (private)
# `_ingest_stage1_page` / `_try_advance_walks`; the WALK SQL must keep its
# column names (`ver_i` / `hb_i` / `inline_i`) in lockstep with that package --
# tests/server/test_delta_history_core.py is the tripwire on upgrades.  The SQL
# is ours rather than the package's because checkpoint ids are `uuid` here.
_DELTA_PAGE_SIZE = 1024


def build_delta_walk_sql(channels: Sequence[str], *, include_cursor: bool) -> str:
    """WALK: newest-first from the target down, one row per checkpoint.

    Params: four per channel (version lookup, blob probe channel, blob probe
    version, inline lookup), then `thread_id, checkpoint_ns, cursor, limit`.
    The first page includes the cursor row (the target, whose parent starts the
    walk); later pages continue strictly below the oldest row read.  Ancestors
    always have smaller ids (uuid6 is time-ordered), so nothing newer than the
    target is scanned.
    """
    cols = []
    for i in range(len(channels)):
        # A blob wins over an inline reading: for a snapshot written by the
        # pre-0.19 checkpointer the inline slot holds a `true` marker, not the
        # value.  `type <> 'empty'` keeps WALK and FETCH in agreement on
        # tombstone rows.
        cols.append(
            f"checkpoint -> 'channel_versions' ->> %s AS ver_{i}"
            f", EXISTS (SELECT 1 FROM checkpoint_blobs b{i}"
            f" WHERE b{i}.thread_id = checkpoints.thread_id"
            f" AND b{i}.checkpoint_ns = checkpoints.checkpoint_ns"
            f" AND b{i}.channel = %s"
            f" AND b{i}.version = checkpoint -> 'channel_versions' ->> %s"
            f" AND b{i}.type <> 'empty') AS hb_{i}"
            f", checkpoint -> 'channel_values' -> %s AS inline_{i}",
        )
    return (
        "SELECT checkpoint_id::text AS checkpoint_id, parent_checkpoint_id::text AS parent_checkpoint_id, "
        + ", ".join(cols)
        + " FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s"
        + f" AND checkpoint_id {'<=' if include_cursor else '<'} %s::uuid"
        + " ORDER BY checkpoint_id DESC LIMIT %s"
    )


def build_delta_fetch_sql(
    *,
    channels_with_chain: Sequence[str],
    channels_with_seed: Sequence[str],
) -> str:
    """FETCH: one branch per channel with chain writes (`_kind = 'w'`), one per
    channel that found a seed blob (`_kind = 'b'`).  Per-channel branches avoid
    the over-fetch a single `channel = ANY(..) AND checkpoint_id = ANY(union)`
    would cause when channels have different chain depths.

    Params, in order: `[thread_id, ns, channel, chain_ids]` per chain channel,
    then `[thread_id, ns, channel, seed_version]` per seed channel.  Returns ""
    when there is nothing to fetch.
    """
    branches = [
        "SELECT 'w'::text AS _kind, checkpoint_id::text AS checkpoint_id, channel, type, blob, "
        "task_id::text AS task_id, task_path, idx, NULL::text AS version "
        "FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = %s AND channel = %s "
        "AND checkpoint_id = ANY(%s::uuid[])"
        for _ in channels_with_chain
    ]
    branches += [
        "SELECT 'b'::text AS _kind, NULL::text AS checkpoint_id, channel, type, blob, "
        "NULL::text AS task_id, NULL::text AS task_path, NULL::int AS idx, version "
        "FROM checkpoint_blobs WHERE thread_id = %s AND checkpoint_ns = %s AND channel = %s AND version = %s"
        for _ in channels_with_seed
    ]
    return " UNION ALL ".join(branches)


def assemble_delta_entries(
    channels: Sequence[str],
    *,
    chain_by_ch: dict[str, list[str]],
    seed_ver_by_ch: dict[str, str | None],
    seed_inline_by_ch: dict[str, Any],
    fetch_rows: Sequence[dict],
) -> dict[str, cpb.DeltaChannelHistoryEntry]:
    """Demux the FETCH rows into one `DeltaChannelHistoryEntry` per channel.

    Values stay serialized -- the client decodes them.  Writes are ordered the
    way live execution applied them (`writes_sort_key` within a checkpoint,
    oldest checkpoint first).  `seed` is left unset when the walk reached the
    root without finding a stored value or the seed blob is the `empty`
    tombstone; the client reads absence as "start empty".
    """
    writes: dict[str, dict[str, list[dict]]] = {ch: {} for ch in channels}
    seed_blob: dict[tuple[str, str], tuple[str, bytes]] = {}
    for r in fetch_rows:
        if r["_kind"] == "w":
            writes.setdefault(r["channel"], {}).setdefault(r["checkpoint_id"], []).append(r)
        else:
            seed_blob[r["channel"], r["version"]] = (r["type"], r["blob"])

    out: dict[str, cpb.DeltaChannelHistoryEntry] = {}
    for ch in channels:
        entry = cpb.DeltaChannelHistoryEntry()
        # The chain is newest-first; emit oldest checkpoint first.
        for cid in reversed(chain_by_ch.get(ch) or []):
            rows = sorted(
                writes.get(ch, {}).get(cid, []),
                key=lambda w: writes_sort_key(w["task_path"] or "", w["task_id"], w["idx"]),
            )
            for w in rows:
                entry.writes.append(
                    epb.PendingWrite(
                        task_id=w["task_id"],
                        channel=ch,
                        value=_channel_value(w["type"], w["blob"]),
                    ),
                )
        version = seed_ver_by_ch.get(ch)
        if version is not None:
            blob = seed_blob.get((ch, version))
            if blob is not None and blob[0] != "empty":
                entry.seed.CopyFrom(_channel_value(*blob))
            elif ch in seed_inline_by_ch:
                # Inline primitive: lives in the checkpoint row, so FETCH has no row for it.
                entry.seed.CopyFrom(_channel_value("json", meteorjson.dumps(seed_inline_by_ch[ch])))
        out[ch] = entry
    return out


async def get_delta_channel_history(request) -> dict[str, cpb.DeltaChannelHistoryEntry]:
    channels = list(request.channels)
    if not channels:
        return {}
    thread_id, ns = request.thread_id, request.checkpoint_ns
    target = request.checkpoint_id
    if not target:  # empty id => the latest checkpoint, as in get_tuple
        row = await db.fetchrow(
            "SELECT checkpoint_id::text AS checkpoint_id FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (thread_id, ns),
        )
        if row is None:
            return {ch: cpb.DeltaChannelHistoryEntry() for ch in channels}
        target = row["checkpoint_id"]

    parent_of: dict[str, str | None] = {}
    ver_by_i_by_cid: list[dict[str, str | None]] = [{} for _ in channels]
    hb_by_i_by_cid: list[dict[str, bool]] = [{} for _ in channels]
    inline_by_i_by_cid: list[dict[str, Any]] = [{} for _ in channels]
    chain_by_ch: dict[str, list[str]] = {ch: [] for ch in channels}
    seed_ver_by_ch: dict[str, str | None] = dict.fromkeys(channels)
    seed_inline_by_ch: dict[str, Any] = {}
    walk_cursor_by_ch: dict[str, str | None] = {}
    seeded: set[str] = set()

    channel_params = [ch for ch in channels for _ in range(4)]
    cursor, include_cursor = target, True
    async with db.conn() as c:
        while True:
            page = await db.fetch(
                build_delta_walk_sql(channels, include_cursor=include_cursor),
                [*channel_params, thread_id, ns, cursor, _DELTA_PAGE_SIZE],
                c=c,
            )
            if not page:
                break
            oldest = BasePostgresSaver._ingest_stage1_page(  # noqa: SLF001
                page,
                channels,
                parent_of,
                ver_by_i_by_cid,
                hb_by_i_by_cid,
                inline_by_i_by_cid,
            )
            BasePostgresSaver._try_advance_walks(  # noqa: SLF001
                target,
                channels,
                parent_of,
                ver_by_i_by_cid,
                hb_by_i_by_cid,
                inline_by_i_by_cid,
                chain_by_ch,
                seed_ver_by_ch,
                seed_inline_by_ch,
                walk_cursor_by_ch,
                seeded,
            )
            if len(seeded) == len(channels) or len(page) < _DELTA_PAGE_SIZE:
                break
            cursor, include_cursor = oldest, False

        with_chain = [ch for ch in channels if chain_by_ch[ch]]
        with_seed = [ch for ch in channels if seed_ver_by_ch[ch] is not None]
        fetch_sql = build_delta_fetch_sql(
            channels_with_chain=with_chain,
            channels_with_seed=with_seed,
        )
        fetch_rows: list[dict] = []
        if fetch_sql:
            params: list[Any] = []
            for ch in with_chain:
                params += [thread_id, ns, ch, chain_by_ch[ch]]
            for ch in with_seed:
                params += [thread_id, ns, ch, seed_ver_by_ch[ch]]
            fetch_rows = await db.fetch(fetch_sql, params, c=c)
    return assemble_delta_entries(
        channels,
        chain_by_ch=chain_by_ch,
        seed_ver_by_ch=seed_ver_by_ch,
        seed_inline_by_ch=seed_inline_by_ch,
        fetch_rows=fetch_rows,
    )


# -- deletion / copy ----------------------------------------------------------
async def enqueue_thread_delete(thread_ids: list, *, c=None) -> None:
    await db.execute(
        "INSERT INTO checkpoint_delete_queue (thread_id, checkpoint_ns, checkpoint_id) "
        "SELECT thread_id, checkpoint_ns, checkpoint_id FROM checkpoints WHERE thread_id = ANY(%s::uuid[]) "
        "ON CONFLICT DO NOTHING",
        ([str(t) for t in thread_ids],),
        c=c,
    )


async def delete_for_threads(thread_ids: list, *, c=None) -> None:
    ids = [str(t) for t in thread_ids]
    for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        await db.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s::uuid[])", (ids,), c=c)


# A DeltaChannel stores only what each step added; later state is rebuilt from the
# checkpoints and writes of earlier ones, whichever run made them.  Such checkpoints
# count the steps since the channel's last full snapshot in their metadata.
_HAS_DELTA = "COALESCE(metadata -> 'counters_since_delta_snapshot', 'null') NOT IN ('null', '{}')"


async def _delete_for_runs(ids: list[str], *, c=None) -> None:
    await db.execute(
        "DELETE FROM checkpoint_writes WHERE (checkpoint_id, thread_id, checkpoint_ns) IN "
        "(SELECT checkpoint_id, thread_id, checkpoint_ns FROM checkpoints WHERE run_id = ANY(%s::uuid[]))",
        (ids,),
        c=c,
    )
    await db.execute("DELETE FROM checkpoints WHERE run_id = ANY(%s::uuid[])", (ids,), c=c)


async def delete_for_runs(run_ids: list, *, c=None) -> None:
    """Drop the checkpoints of deleted runs, except runs with DeltaChannel state (Go: keptDeltaRuns)."""
    ids = [str(r) for r in run_ids]
    kept = {
        str(r["run_id"])
        for r in await db.fetch(
            f"SELECT DISTINCT run_id FROM checkpoints WHERE run_id = ANY(%s::uuid[]) AND {_HAS_DELTA}",
            (ids,),
            c=c,
        )
    }
    await _delete_for_runs([i for i in ids if i not in kept], c=c)


async def delete_for_rolled_back_runs(run_ids: list, *, c=None) -> None:
    """Undo runs.  They are normally the newest on their thread, so even DeltaChannel
    checkpoints can go, unless another run already continued from them (Go: rolledBackDeltaRuns)."""
    ids = [str(r) for r in run_ids]
    kept = {
        str(r["run_id"])
        for r in await db.fetch(
            f"SELECT DISTINCT p.run_id FROM (SELECT * FROM checkpoints WHERE run_id = ANY(%s::uuid[]) AND {_HAS_DELTA}) p "
            "JOIN checkpoints child ON child.thread_id = p.thread_id AND child.checkpoint_ns = p.checkpoint_ns "
            "AND child.parent_checkpoint_id = p.checkpoint_id AND child.run_id IS DISTINCT FROM p.run_id",
            (ids,),
            c=c,
        )
    }
    await _delete_for_runs([i for i in ids if i not in kept], c=c)


_ORPHAN_BLOBS = """
DELETE FROM checkpoint_blobs b
WHERE (b.thread_id, b.checkpoint_ns) IN (SELECT * FROM unnest(%s::uuid[], %s::text[]))
  AND NOT EXISTS (
      SELECT 1 FROM checkpoints c
      CROSS JOIN LATERAL jsonb_each_text(NULLIF(c.checkpoint -> 'channel_versions', 'null'::jsonb)) cv
      WHERE c.thread_id = b.thread_id AND c.checkpoint_ns = b.checkpoint_ns
        AND cv.key = b.channel AND cv.value = b.version)
"""


async def delete_checkpoints(keys: list[tuple], *, c=None) -> None:
    """Delete specific checkpoints, their writes, and blobs no remaining checkpoint references."""
    if not keys:
        return
    tids = [str(k[0]) for k in keys]
    nss = [k[1] for k in keys]
    cids = [str(k[2]) for k in keys]
    match = "(thread_id, checkpoint_ns, checkpoint_id) IN (SELECT * FROM unnest(%s::uuid[], %s::text[], %s::uuid[]))"

    async def run(conn):
        await db.execute(f"DELETE FROM checkpoint_writes WHERE {match}", (tids, nss, cids), c=conn)
        await db.execute(f"DELETE FROM checkpoints WHERE {match}", (tids, nss, cids), c=conn)
        pairs = sorted(set(zip(tids, nss, strict=True)))
        await db.execute(_ORPHAN_BLOBS, ([p[0] for p in pairs], [p[1] for p in pairs]), c=conn)

    if c is not None:
        await run(c)
    else:
        async with db.tx() as conn:
            await run(conn)


async def _delta_ancestors(thread_id, ns: str, head) -> tuple[set, list[tuple]]:
    """Ancestors of `head` its DeltaChannels are rebuilt from (Go: ComputeDeltaKeepSet).

    Walk up the parents until every delta channel reached its last full snapshot, keeping
    the checkpoints that hold writes to one of them.  Returns the ids to keep and, where
    checkpoints between two kept ones go, the (new parent, child) links to write.
    """
    rows = {
        r["checkpoint_id"]: r
        for r in await db.fetch(
            "SELECT checkpoint_id, parent_checkpoint_id, metadata -> 'counters_since_delta_snapshot' AS counters, "
            "ARRAY(SELECT DISTINCT w.channel FROM checkpoint_writes w WHERE w.thread_id = c.thread_id "
            "AND w.checkpoint_ns = c.checkpoint_ns AND w.checkpoint_id = c.checkpoint_id) AS written "
            "FROM checkpoints c WHERE thread_id = %s AND checkpoint_ns = %s",
            (thread_id, ns),
        )
    }

    def snapshotted(row) -> set[str]:  # counters: channel -> [updates, steps] since its snapshot
        return {ch for ch, (_updates, steps) in (row["counters"] or {}).items() if steps == 0}

    open_channels = set(rows[head]["counters"] or {}) - snapshotted(rows[head])
    kept, links, child = set(), [], head
    current = rows[head]["parent_checkpoint_id"]
    while open_channels and current in rows:
        row = rows[current]
        seeds = open_channels & snapshotted(row)
        if seeds or open_channels & set(row["written"]):
            kept.add(current)
            if rows[child]["parent_checkpoint_id"] != current:
                links.append((current, child))
            child = current
        open_channels -= seeds
        current = row["parent_checkpoint_id"]
    return kept, links


async def prune_keep_latest(thread_ids: list) -> None:
    heads = await db.fetch(
        "SELECT DISTINCT ON (thread_id, checkpoint_ns) thread_id, checkpoint_ns, checkpoint_id "
        "FROM checkpoints WHERE thread_id = ANY(%s::uuid[]) ORDER BY thread_id, checkpoint_ns, checkpoint_id DESC",
        ([str(t) for t in thread_ids],),
    )
    for h in heads:
        key = (h["thread_id"], h["checkpoint_ns"])
        kept, links = await _delta_ancestors(*key, h["checkpoint_id"])
        old = await db.fetch(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id < %s",
            (*key, h["checkpoint_id"]),
        )
        async with db.tx() as c:
            for parent, child in links:
                await db.execute(
                    "UPDATE checkpoints SET parent_checkpoint_id = %s WHERE thread_id = %s AND checkpoint_ns = %s "
                    "AND checkpoint_id = %s",
                    (parent, *key, child),
                    c=c,
                )
            await delete_checkpoints(
                [(*key, r["checkpoint_id"]) for r in old if r["checkpoint_id"] not in kept],
                c=c,
            )


async def copy_thread(src: str, dst: str, *, c=None) -> None:
    await db.execute(
        "INSERT INTO checkpoints (metadata,thread_id,run_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id,checkpoint) "
        "SELECT jsonb_set(metadata, '{thread_id}', to_jsonb(%s::text)), %s, run_id, checkpoint_ns, checkpoint_id, "
        "parent_checkpoint_id, checkpoint FROM checkpoints WHERE thread_id = %s",
        (dst, dst, src),
        c=c,
    )
    await db.execute(
        "INSERT INTO checkpoint_blobs (thread_id,checkpoint_ns,channel,version,type,blob) "
        "SELECT %s, checkpoint_ns, channel, version, type, blob FROM checkpoint_blobs WHERE thread_id = %s",
        (dst, src),
        c=c,
    )
    await db.execute(
        "INSERT INTO checkpoint_writes (thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel,type,blob,task_path) "
        "SELECT %s, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob, task_path "
        "FROM checkpoint_writes WHERE thread_id = %s",
        (dst, src),
        c=c,
    )
