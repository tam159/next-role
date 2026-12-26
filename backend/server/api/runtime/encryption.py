"""JSON decryption for the in-memory runtime; Go core encrypts.

The Postgres runtime replaces this module with its own.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from server.api.encryption.middleware import decrypt_json_if_needed

if TYPE_CHECKING:
    from server.api.encryption.aes_json import AesEncryptionInstance
    from server.api.encryption.custom import JsonEncryptionWrapper, ModelType

ENCRYPTION_FIELDS: dict[str, tuple[str, ...]] = {"store": ("value",)}

NEVER_ENCRYPT_FIELDS = frozenset(
    {
        "thread_id",
        "run_id",
        "assistant_id",
        "graph_id",
        "checkpoint_id",
        "task_id",
        "__pregel_checkpointer",
        "__pregel_resuming",
        "__pregel_durability",
        "__pregel_stream",
        "__pregel_task_id",
        "__pregel_checkpoint_ns",
        "__after_seconds__",
        "__request_start_time_ms__",
        "__encryption_context__",
        "__blob_encryption_context__",
        "langgraph_version",
        "langgraph_api_version",
        "langgraph_plan",
        "langgraph_host",
        "langgraph_api_url",
        "langgraph_graph_load_ms",
        "langgraph_request_id",
        "langgraph_auth_user_id",
        "langgraph_auth_permissions",
    },
)

NEVER_ENCRYPT_PATHS = frozenset(
    {
        "run.kwargs.config.recursion_limit",
        "run.kwargs.config.max_concurrency",
        "run.kwargs.temporary",
        "run.kwargs.config.configurable.ttl",
        "checkpoint.metadata.source",
        "checkpoint.metadata.step",
        "checkpoint.metadata.parents",
        "checkpoint.metadata.run_attempt",
        "checkpoint.metadata.counters_since_delta_snapshot",
    },
)


def should_skip_encryption(key: str, path: str) -> bool:
    return key in NEVER_ENCRYPT_FIELDS or f"{path}.{key}" in NEVER_ENCRYPT_PATHS


def encryption_fields(model_type: ModelType) -> list[str]:
    """Return fields Python still decrypts: custom-store values only."""
    return list(ENCRYPTION_FIELDS[model_type])


async def decrypt_fields(
    obj: dict[str, Any],
    model_type: ModelType,
    fields: list[str],
    encryption_instance: JsonEncryptionWrapper | AesEncryptionInstance | None,
) -> None:
    """Decrypt top-level fields in place."""
    names = [name for name in fields if obj.get(name)]
    values = await asyncio.gather(
        *(
            decrypt_json_if_needed(
                obj[name],
                encryption_instance,
                model_type,
                field=name,
            )
            for name in names
        ),
    )
    obj.update(zip(names, values, strict=True))
