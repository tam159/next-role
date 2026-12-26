"""Rows written by the previous in-process checkpointer still load through the core.

Before the core owned checkpoints, the API process wrote `checkpoints`,
`checkpoint_blobs` and `checkpoint_writes` itself. Those rows are still in
every existing database; `row_to_tuple` must decode them unchanged.
"""

import uuid

import meteorjson

from server.core_server.checkpoint import row_to_tuple

TID = uuid.uuid4()
CID = uuid.uuid4()
PARENT = uuid.uuid4()


def _row(**overrides: object) -> dict:
    row: dict = {
        "thread_id": TID,
        "checkpoint_ns": "",
        "checkpoint_id": CID,
        "parent_checkpoint_id": PARENT,
        "checkpoint": {
            "v": 4,
            "id": str(CID),
            "ts": "2026-11-30T10:00:00+00:00",
            # the old writer left a `true` marker inline next to a snapshot blob
            "channel_values": {"messages": True, "turns": 3},
            "channel_versions": {"messages": "7.1", "turns": "7.2", "files": "6.4"},
            "versions_seen": {"agent": {"messages": "6.9"}},
            "updated_channels": ["messages"],
        },
        "metadata": {
            "source": "loop",
            "step": 12,
            "parents": {},
            "run_id": "run-1",
            "owner": "alice",
            "counters_since_delta_snapshot": {"messages": 4},
        },
        "channel_values": [
            [b"messages", b"msgpack", b"\x91\x01", b"7.1"],
            [b"files", b"empty", b"", b"6.4"],
        ],
        # no task_path column value on rows older than the column
        "pending_writes": [
            [b"task-b", b"messages", b"msgpack", b"\x02", b"0", b""],
            [b"task-a", b"messages", b"msgpack", b"\x01", b"1", None],
            [b"task-a", b"messages", b"msgpack", b"\x00", b"0", b""],
        ],
    }
    row.update(overrides)
    return row


def test_snapshot_blob_overrides_the_inline_marker() -> None:
    values = row_to_tuple(_row()).checkpoint.channel_values
    assert values["messages"].serialized_value.encoding == "msgpack"
    assert bytes(values["messages"].serialized_value.value) == b"\x91\x01"


def test_inline_primitives_are_returned_as_json() -> None:
    turns = row_to_tuple(_row()).checkpoint.channel_values["turns"]
    assert (turns.serialized_value.encoding, bytes(turns.serialized_value.value)) == ("json", b"3")


def test_empty_tombstone_blobs_are_skipped() -> None:
    assert "files" not in row_to_tuple(_row()).checkpoint.channel_values


def test_legacy_writes_order_by_task_id_then_idx() -> None:
    writes = row_to_tuple(_row()).pending_writes
    assert [(w.task_id, bytes(w.value.serialized_value.value)) for w in writes] == [
        ("task-a", b"\x00"),
        ("task-a", b"\x01"),
        ("task-b", b"\x02"),
    ]


def test_task_path_orders_writes_before_task_id() -> None:
    row = _row(
        pending_writes=[
            [b"task-a", b"messages", b"msgpack", b"\x01", b"0", b"~1"],
            [b"task-z", b"messages", b"msgpack", b"\x00", b"0", b"~0"],
        ],
    )
    assert [w.task_id for w in row_to_tuple(row).pending_writes] == ["task-z", "task-a"]


def test_metadata_extras_round_trip() -> None:
    metadata = row_to_tuple(_row()).metadata
    assert metadata.step == 12
    assert metadata.run_id == "run-1"
    # delta-snapshot counters decide when the next snapshot is due
    assert meteorjson.loads(metadata.extras["counters_since_delta_snapshot"]) == {"messages": 4}
    assert meteorjson.loads(metadata.extras["owner"]) == "alice"


def test_config_and_parent_are_reported_as_strings() -> None:
    out = row_to_tuple(_row())
    assert out.config.checkpoint_id == str(CID)
    assert out.parent_config.checkpoint_id == str(PARENT)
    assert out.checkpoint.channel_versions["messages"] == "7.1"


def test_channel_selection_limits_the_loaded_values() -> None:
    values = row_to_tuple(_row(), {"turns"}).checkpoint.channel_values
    assert set(values) == {"turns"}
