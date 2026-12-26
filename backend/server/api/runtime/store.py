import functools
import importlib
import importlib.util
import sys
import threading
import warnings
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import server.api.config as api_config
from server.api import timing
from server.api.encryption.context import get_encryption_context
from server.api.timing import profiled_import
from server.grpc_common.store import GrpcStore

if TYPE_CHECKING:
    from langchain_core.embeddings import Embeddings


@functools.lru_cache(maxsize=1)
def _get_init_embeddings() -> Callable[[str, ...], "Embeddings"] | None:
    try:
        from langchain.embeddings import (  # noqa: PLC0415  # ty: ignore[unresolved-import]
            init_embeddings,
        )

        return init_embeddings
    except ImportError:
        return None


@timing.timer(
    message="Loading embeddings {embeddings_path}",
    metadata_fn=lambda index_config: {"embeddings_path": index_config.get("embed")},
    warn_threshold_secs=5,
    warn_message="Loading embeddings '{embeddings_path}' took longer than expected",
    error_threshold_secs=10,
)
def resolve_embeddings(index_config: dict) -> "Embeddings":
    """Return embeddings from config.

    Args:
        index_config: Configuration for the vector store index
            Must contain an "embed" key specifying either:
            - A path to a Python file and function (e.g. "./embeddings.py:get_embeddings")
            - A LangChain embeddings identifier (e.g. "openai:text-embedding-3-small")

    Returns:
        Embeddings: A LangChain embeddings instance

    Raises:
        ValueError: If embeddings cannot be loaded from the config
    """
    from langchain_core.embeddings import Embeddings  # noqa: PLC0415
    from langgraph.store.base import ensure_embeddings  # noqa: PLC0415

    embed = index_config["embed"]
    if isinstance(embed, Embeddings):
        return embed
    if callable(embed):
        return ensure_embeddings(embed)
    if not isinstance(embed, str):
        raise ValueError(
            f"Embeddings config must be a string or callable, got: {type(embed).__name__}",
        )
    if ".py:" in embed:
        module_name, function = embed.rsplit(":", 1)
        module_name = module_name.rstrip(":")

        try:
            with profiled_import(embed):
                if "/" in module_name:
                    # Load from file path
                    modname = module_name.replace("/", "__").replace(".py", "").replace(" ", "_")
                    modspec = importlib.util.spec_from_file_location(
                        modname,
                        module_name,
                    )
                    if modspec is None:
                        raise ValueError(
                            f"Could not find embeddings file: {module_name}",
                        )
                    module = importlib.util.module_from_spec(modspec)
                    sys.modules[modname] = module
                    modspec.loader.exec_module(module)
                else:
                    # Load from Python module
                    module = importlib.import_module(module_name)

            embedding_fn = getattr(module, function, None)
            if embedding_fn is None:
                raise ValueError(
                    f"Could not find embeddings function '{function}' in module: {module_name}",
                )

            if isinstance(embedding_fn, Embeddings):
                return embedding_fn
            elif not callable(embedding_fn):
                raise ValueError(
                    f"Embeddings function '{function}' in module: {module_name} is not callable",
                )

            return ensure_embeddings(embedding_fn)

        except ImportError as e:
            e.add_note(f"Could not import embeddings module:\n{module_name}\n\n")
            if api_config.API_VARIANT == "local_dev":
                e.add_note(
                    "If you're in development mode, make sure you've installed your project "
                    "and its dependencies:\n"
                    "- For requirements.txt: pip install -r requirements.txt\n"
                    "- For pyproject.toml: pip install -e .\n",
                )
            raise
        except FileNotFoundError as e:
            raise ValueError(f"Could not find embeddings file: {module_name}") from e

    else:
        # Load from LangChain embeddings
        init_embeddings = _get_init_embeddings()
        if init_embeddings is None:
            raise ValueError(
                f"Could not load LangChain embeddings '{embed}'. "
                "Loading embeddings by provider:identifier requires the langchain package (>=0.3.9). "
                "Install it with: pip install 'langchain>=0.3.9'"
                " or specify 'embed' as a path to a "
                "variable in a Python file instead.",
            )
        # Capture warnings
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=("The function `init_embeddings` is in beta."),
            )
            return init_embeddings(embed)


_STORE_CONFIG: api_config.StoreConfig = {}


def set_store_config(config: api_config.StoreConfig) -> None:
    global _STORE_CONFIG
    _STORE_CONFIG = config.copy()
    if "index" not in _STORE_CONFIG or not _STORE_CONFIG["index"]:
        return
    _STORE_CONFIG["index"]["embed"] = resolve_embeddings(_STORE_CONFIG["index"])


_STORE = threading.local()


def start_store() -> None:
    _STORE.store = GrpcStore(
        api_config.LSD_GRPC_SERVER_ADDRESS,
        index=_STORE_CONFIG.get("index"),
        ttl=_STORE_CONFIG.get("ttl"),
        encryption_context_provider=get_encryption_context
        if api_config.LANGGRAPH_ENCRYPTION
        else None,
        max_receive_message_bytes=api_config.GRPC_CLIENT_MAX_RECV_MSG_BYTES,
        max_send_message_bytes=api_config.GRPC_CLIENT_MAX_SEND_MSG_BYTES,
    )


async def reconnect_after_resume() -> None:
    """Close the store's connection after a resume from a memory snapshot; the next call opens a new one."""
    if (store := getattr(_STORE, "store", None)) is not None:
        await store.aclose()


def get_store_config() -> api_config.StoreConfig:
    return _STORE_CONFIG


def Store(*args: Any, **kwargs: Any) -> GrpcStore:
    if not hasattr(_STORE, "store"):
        if not _STORE_CONFIG and api_config.STORE_CONFIG:
            set_store_config(api_config.STORE_CONFIG)
        start_store()
    return _STORE.store
