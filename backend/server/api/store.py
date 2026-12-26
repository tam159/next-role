import asyncio
import importlib.util
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from random import choice
from typing import Any, cast

import structlog
from langgraph.graph import StateGraph
from langgraph.pregel import Pregel
from langgraph.store.base import BaseStore

from server.api import config, timing
from server.api.asyncio import as_asynccontextmanager
from server.api.encryption import get_encryption
from server.api.encryption.custom import ModelType
from server.api.encryption.shared import ENCRYPTION_CONTEXT_KEY
from server.api.serde import Fragment, json_loads
from server.api.timing import profiled_import
from server.api.utils.config import run_in_executor
from server.runtime.encryption import decrypt_fields, encryption_fields
from server.runtime.store import Store

logger = structlog.stdlib.get_logger(__name__)

CUSTOM_STORE: BaseStore | Callable[[], BaseStore] | None = None
STORE_STACK = threading.local()


async def get_store() -> BaseStore:
    if CUSTOM_STORE:
        if not hasattr(STORE_STACK, "stack"):
            stack = AsyncExitStack()
            STORE_STACK.stack = stack
            store = await stack.enter_async_context(_yield_store(CUSTOM_STORE))
            STORE_STACK.store = store
            await logger.ainfo(f"Using custom store: {store}", kind=str(type(store)))
            return store
        return STORE_STACK.store
    else:
        return Store()


# Go core encrypts the built-in store, and custom stores own their data format
# and remain plaintext here. Custom-store values written with an encryption
# context marker are still decrypted on read.
def _bypass_store_decryption(item: dict[str, Any]) -> bool:
    if CUSTOM_STORE is None:
        return True
    value = item.get("value")
    return not isinstance(value, dict) or ENCRYPTION_CONTEXT_KEY not in value


async def decrypt_response(
    obj: Mapping[str, Any],
    model_type: ModelType,
    *,
    plaintext_from_core: bool,
) -> dict[str, Any]:
    """Decrypt runtime-owned fields, or return Go-decrypted data unchanged."""
    if plaintext_from_core:
        return obj

    encryption_instance = get_encryption()
    if encryption_instance is None:
        # Even without encryption, the error field is stored as bytes (bytea column)
        # and must be parsed to return as a dict in the API response.
        error = obj.get("error")
        if isinstance(error, bytes | memoryview | Fragment):
            result = dict(obj)
            error_bytes = cast(
                "bytes | Fragment",
                bytes(error) if isinstance(error, memoryview) else error,
            )
            result["error"] = json_loads(error_bytes)
            return result
        return obj

    field_names = encryption_fields(model_type)
    result = dict(obj)
    for field_name in field_names:
        value = result.get(field_name)
        if isinstance(value, (bytes, bytearray, memoryview, str, Fragment)):
            result[field_name] = json_loads(value)
    await decrypt_fields(result, model_type, field_names, encryption_instance)
    return result


async def _decrypt_store_item(item: Any) -> dict[str, Any]:
    data = item.dict()
    return await decrypt_response(
        data,
        "store",
        plaintext_from_core=_bypass_store_decryption(data),
    )


async def put_item(
    namespace: tuple[str, ...],
    key: str,
    value: dict[str, Any],
    *,
    index: bool | list[str] | None,
    ttl: float | None,
) -> None:
    await (await get_store()).aput(namespace, key, value, index=index, ttl=ttl)


async def get_item(
    namespace: tuple[str, ...],
    key: str,
    *,
    refresh_ttl: bool | None,
) -> dict[str, Any] | None:
    item = await (await get_store()).aget(namespace, key, refresh_ttl=refresh_ttl)
    if item is None:
        return None
    return await _decrypt_store_item(item)


async def search_items(
    namespace: tuple[str, ...],
    *,
    filter: dict[str, Any] | None,
    limit: int,
    offset: int,
    query: str | None,
    refresh_ttl: bool | None,
) -> list[dict[str, Any]]:
    items = await (await get_store()).asearch(
        namespace,
        filter=filter,
        limit=limit,
        offset=offset,
        query=query,
        refresh_ttl=refresh_ttl,
    )
    return await asyncio.gather(*(_decrypt_store_item(item) for item in items))


async def exit_store():
    if not CUSTOM_STORE:
        return
    if not hasattr(STORE_STACK, "stack"):
        return
    await STORE_STACK.stack.aclose()


@asynccontextmanager
async def _yield_store(value: Any):
    if isinstance(value, BaseStore):
        yield value
    elif hasattr(value, "__aenter__") or hasattr(value, "__enter__") or asyncio.iscoroutine(value):
        async with as_asynccontextmanager(value) as ctx_value:
            yield ctx_value
    elif callable(value):
        async with _yield_store(value()) as ctx_value:
            yield ctx_value
    else:
        raise ValueError(
            f"Unsupported store type: {type(value)}. Expected an instance of BaseStore "
            "or a function or async generator that returns one.",
        )


async def collect_store_from_env() -> None:
    global CUSTOM_STORE
    store_path = None
    if not config.STORE_CONFIG or not (store_path := config.STORE_CONFIG.get("path")):
        return
    await logger.ainfo(
        f"Heads up! You are configuring a custom long-term memory store at {store_path}\n\n"
        "This store will be used IN STEAD OF the built-in (postgres + pgvector) store."
        "Some functionality, such as TTLs and vector search, may not be available."
        "Search performance & other capabilities will depend on the quality of your implementation.",
    )
    # Try to load. The loaded object can either be a BaseStore instance, a function that generates it, etc.
    value = await run_in_executor(None, _load_store, store_path)
    CUSTOM_STORE = value


@timing.timer(
    message="Loading store {store_path}",
    metadata_fn=lambda store_path: {"store_path": store_path},
    warn_threshold_secs=5,
    warn_message="Loading store '{store_path}' took longer than expected",
    error_threshold_secs=10,
)
def _load_store(store_path: str) -> Any:
    with profiled_import(store_path):
        if "/" in store_path or ".py:" in store_path:
            modname = "".join(choice("abcdefghijklmnopqrstuvwxyz") for _ in range(24))
            path_name, function = store_path.rsplit(":", 1)
            module_name = path_name.rstrip(":")
            # Load from file path
            modspec = importlib.util.spec_from_file_location(modname, module_name)
            if modspec is None:
                raise ValueError(f"Could not find store file: {path_name}")
            module = importlib.util.module_from_spec(modspec)
            sys.modules[module_name] = module
            modspec.loader.exec_module(module)

        else:
            path_name, function = store_path.rsplit(".", 1)
            module = importlib.import_module(path_name)

    try:
        store: BaseStore | Callable[[config.StoreConfig], BaseStore] = module.__dict__[function]
    except KeyError as e:
        available = [k for k in module.__dict__ if not k.startswith("__")]
        suggestion = ""
        if available:
            likely = [k for k in available if isinstance(module.__dict__[k], StateGraph | Pregel)]
            if likely:
                likely_ = "\n".join(
                    [f"\t- {path_name}:{k}" if path_name else k for k in likely],
                )
                suggestion = f"\nDid you mean to use one of the following?\n{likely_}"
            elif available:
                suggestion = f"\nFound the following exports: {', '.join(available)}"

        raise ValueError(
            f"Could not find store '{store_path}'. "
            f"Please check that:\n"
            f"1. The file exports a variable named '{store_path}'\n"
            f"2. The variable name in your config matches the export name{suggestion}",
        ) from e
    return store
