"""Native DeltaChannel history in the core (`server.core_server.checkpoint`).

deepagents keeps `messages` and `files` on delta channels, so every thread
state read goes through `Checkpointer.GetDeltaChannelHistory`. The core walks
the checkpoint chain with langgraph-checkpoint-postgres's *private* stage-1
helpers and mirrors their SQL column contract. Those helpers changed shape
once already (3.1.2: `hs_i` -> `hb_i` + `inline_i`), which turned every state
read into a 500 while the unit suite stayed green — the first two tests pin
the contract so the next drift fails here instead of in a running stack.
"""

import inspect
import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from langgraph.checkpoint.postgres.base import BasePostgresSaver

from server.core_server import checkpoint
from server.core_server.servers.checkpointer import CheckpointerServer
from server.grpc_common.proto import checkpointer_pb2 as cpb

if TYPE_CHECKING:
    from collections.abc import Callable

_INGEST_PARAMS = [
    "stage1_rows",
    "channels",
    "parent_of",
    "ver_by_i_by_cid",
    "hb_by_i_by_cid",
    "inline_by_i_by_cid",
]
_ADVANCE_PARAMS = [
    "target_id",
    "channels",
    "parent_of",
    "ver_by_i_by_cid",
    "hb_by_i_by_cid",
    "inline_by_i_by_cid",
    "chain_by_ch",
    "seed_ver_by_ch",
    "seed_inline_by_ch",
    "walk_cursor_by_ch",
    "seeded",
]


def _param_names(fn: Callable[..., Any]) -> list[str]:
    return list(inspect.signature(fn).parameters)


def test_upstream_ingest_stage1_page_signature_matches_our_call() -> None:
    assert _param_names(BasePostgresSaver._ingest_stage1_page) == _INGEST_PARAMS  # noqa: SLF001


def test_upstream_try_advance_walks_signature_matches_our_call() -> None:
    assert _param_names(BasePostgresSaver._try_advance_walks) == _ADVANCE_PARAMS  # noqa: SLF001


def test_upstream_ingest_reads_the_columns_our_walk_selects() -> None:
    source = inspect.getsource(BasePostgresSaver._ingest_stage1_page)  # noqa: SLF001
    for column in (
        '"checkpoint_id"',
        '"parent_checkpoint_id"',
        'f"ver_{i}"',
        'f"hb_{i}"',
        'f"inline_{i}"',
    ):
        assert column in source


def test_walk_sql_binds_four_params_per_channel() -> None:
    sql = checkpoint.build_delta_walk_sql(["messages", "files"], include_cursor=True)
    # per channel: version lookup, blob channel, blob version, inline lookup;
    # then thread_id, checkpoint_ns, cursor, limit
    assert sql.count("%s") == 4 * 2 + 4
    for i in (0, 1):
        assert re.search(rf"AS ver_{i}\b", sql)
        assert re.search(rf"AS hb_{i}\b", sql)
        assert re.search(rf"AS inline_{i}\b", sql)
    assert "checkpoint_id::text AS checkpoint_id" in sql
    assert "parent_checkpoint_id::text AS parent_checkpoint_id" in sql
    assert sql.endswith("ORDER BY checkpoint_id DESC LIMIT %s")


def test_walk_sql_probes_blobs_by_exact_version_and_skips_tombstones() -> None:
    sql = checkpoint.build_delta_walk_sql(["messages"], include_cursor=True)
    assert "b0.version = checkpoint -> 'channel_versions' ->> %s" in sql
    assert "b0.type <> 'empty'" in sql


def test_walk_sql_first_page_includes_the_target_row() -> None:
    first = checkpoint.build_delta_walk_sql(["messages"], include_cursor=True)
    later = checkpoint.build_delta_walk_sql(["messages"], include_cursor=False)
    assert "checkpoint_id <= %s::uuid" in first
    assert "checkpoint_id < %s::uuid" in later


def test_fetch_sql_has_one_branch_per_channel_and_selects_task_path() -> None:
    sql = checkpoint.build_delta_fetch_sql(
        channels_with_chain=["messages", "files"],
        channels_with_seed=["messages"],
    )
    branches = sql.split(" UNION ALL ")
    assert len(branches) == 3
    assert all(b.count("%s") == 4 for b in branches)
    assert all("task_path" in b for b in branches)
    assert "ANY(%s::uuid[])" in branches[0]
    assert checkpoint.build_delta_fetch_sql(channels_with_chain=[], channels_with_seed=[]) == ""


def _write(cid: str, task_id: str, idx: int, blob: bytes, *, task_path: str = "") -> dict:
    return {
        "_kind": "w",
        "checkpoint_id": cid,
        "channel": "messages",
        "type": "msgpack",
        "blob": blob,
        "task_id": task_id,
        "task_path": task_path,
        "idx": idx,
        "version": None,
    }


def _seed(version: str, blob: bytes, type_: str = "msgpack", channel: str = "messages") -> dict:
    return {
        "_kind": "b",
        "checkpoint_id": None,
        "channel": channel,
        "type": type_,
        "blob": blob,
        "task_id": None,
        "task_path": None,
        "idx": None,
        "version": version,
    }


def _assemble(fetch_rows: list[dict], **overrides: object) -> cpb.DeltaChannelHistoryEntry:
    args: dict[str, Any] = {
        "chain_by_ch": {"messages": ["c2", "c1"]},  # newest first, as the walk produces it
        "seed_ver_by_ch": {"messages": None},
        "seed_inline_by_ch": {},
        "fetch_rows": fetch_rows,
    }
    args.update(overrides)
    return checkpoint.assemble_delta_entries(["messages"], **args)["messages"]


def test_assemble_orders_writes_oldest_checkpoint_first_then_by_task() -> None:
    entry = _assemble(
        [
            _write("c2", "t-b", 0, b"c2-b0"),
            _write("c1", "t-a", 1, b"c1-a1"),
            _write("c2", "t-a", 0, b"c2-a0", task_path="~0"),
            _write("c1", "t-a", 0, b"c1-a0"),
        ],
    )
    # c1 before c2; inside a checkpoint by (task_path, task_id, idx)
    assert [bytes(w.value.serialized_value.value) for w in entry.writes] == [
        b"c1-a0",
        b"c1-a1",
        b"c2-b0",
        b"c2-a0",
    ]
    assert {w.channel for w in entry.writes} == {"messages"}
    assert not entry.HasField("seed")


def test_assemble_blob_seed_wins_over_the_inline_marker() -> None:
    # A snapshot written by the pre-0.19 checkpointer left `true` inline next to the blob.
    entry = _assemble(
        [_seed("7.1", b"snapshot")],
        seed_ver_by_ch={"messages": "7.1"},
        seed_inline_by_ch={"messages": True},
    )
    assert entry.seed.serialized_value.encoding == "msgpack"
    assert bytes(entry.seed.serialized_value.value) == b"snapshot"


def test_assemble_inline_primitive_seed_is_sent_as_json() -> None:
    entry = _assemble(
        [],
        seed_ver_by_ch={"messages": "3.9"},
        seed_inline_by_ch={"messages": "hello"},
    )
    assert entry.seed.serialized_value.encoding == "json"
    assert bytes(entry.seed.serialized_value.value) == b'"hello"'


def test_assemble_ignores_the_empty_tombstone_blob() -> None:
    entry = _assemble([_seed("7.1", b"", type_="empty")], seed_ver_by_ch={"messages": "7.1"})
    assert not entry.HasField("seed")


class _FakeDb:
    """Serves the WALK page, then the FETCH rows, and records every query."""

    def __init__(self, walk_page: list[dict], fetch_rows: list[dict]) -> None:
        self.pages = [walk_page, fetch_rows]
        self.calls: list[tuple[str, list]] = []

    @asynccontextmanager
    async def conn(self):
        yield object()

    async def fetch(self, sql: str, params: list | None = None, *, c: object = None) -> list[dict]:
        self.calls.append((sql, list(params or [])))
        return self.pages.pop(0)

    async def fetchrow(
        self,
        sql: str,
        params: tuple | None = None,
        *,
        c: object = None,
    ) -> dict | None:
        self.calls.append((sql, list(params or [])))
        return {"checkpoint_id": "c3"}


def _walk_row(
    cid: str,
    parent: str | None,
    *,
    ver: str | None,
    has_blob: bool,
    inline: object = None,
) -> dict:
    return {
        "checkpoint_id": cid,
        "parent_checkpoint_id": parent,
        "ver_0": ver,
        "hb_0": has_blob,
        "inline_0": inline,
    }


async def test_history_walks_from_the_target_to_the_nearest_snapshot(monkeypatch) -> None:
    fake = _FakeDb(
        walk_page=[
            _walk_row("c3", "c2", ver="9.3", has_blob=False),
            _walk_row("c2", "c1", ver="8.2", has_blob=False),
            _walk_row("c1", "c0", ver="7.1", has_blob=True),  # snapshot: the seed
            _walk_row("c0", None, ver="1.0", has_blob=True),  # older snapshot, never reached
        ],
        fetch_rows=[
            _write("c2", "t", 0, b"w2"),
            _write("c1", "t", 0, b"w1"),
            _seed("7.1", b"snapshot"),
        ],
    )
    monkeypatch.setattr(checkpoint, "db", fake)
    request = cpb.GetDeltaChannelHistoryRequest(
        thread_id="thread",
        checkpoint_ns="",
        checkpoint_id="c3",
        channels=["messages"],
    )

    response = await CheckpointerServer().GetDeltaChannelHistory(request, None)

    entry = response.entries["messages"]
    assert bytes(entry.seed.serialized_value.value) == b"snapshot"
    assert [bytes(w.value.serialized_value.value) for w in entry.writes] == [b"w1", b"w2"]
    (walk_sql, walk_params), (_, fetch_params) = fake.calls
    assert "checkpoint_id <= %s::uuid" in walk_sql
    page_size = checkpoint._DELTA_PAGE_SIZE  # noqa: SLF001
    assert walk_params == ["messages"] * 4 + ["thread", "", "c3", page_size]
    # chain = the target's ancestors down to the seed checkpoint; the target's
    # own writes are not replayed
    assert fetch_params == ["thread", "", "messages", ["c2", "c1"], "thread", "", "messages", "7.1"]


async def test_history_resolves_the_latest_checkpoint_when_no_id_is_given(monkeypatch) -> None:
    fake = _FakeDb(walk_page=[_walk_row("c3", None, ver="9.3", has_blob=False)], fetch_rows=[])
    monkeypatch.setattr(checkpoint, "db", fake)
    request = cpb.GetDeltaChannelHistoryRequest(thread_id="thread", channels=["messages"])

    entries = await checkpoint.get_delta_channel_history(request)

    assert "ORDER BY checkpoint_id DESC LIMIT 1" in fake.calls[0][0]
    assert fake.calls[1][1][-2] == "c3"
    # root reached without a stored value: no seed, no writes — "start empty"
    assert not entries["messages"].HasField("seed")
    assert len(entries["messages"].writes) == 0
