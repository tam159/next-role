"""Checkpoints are written by the core over gRPC (`GrpcCheckpointer`); nothing to run here."""

from server.api.runtime.checkpoint import (
    start_checkpoint_ingestion_loop,
    stop_checkpoint_ingestion_loop,
)

__all__ = ["start_checkpoint_ingestion_loop", "stop_checkpoint_ingestion_loop"]


def __getattr__(name: str):
    if name == "Checkpointer":
        # server.api._checkpointer asks for this only when PREFER_GRPC_CHECKPOINTER=false.
        raise ImportError(
            "There is no direct-to-Postgres Python Checkpointer in this server; "
            "keep PREFER_GRPC_CHECKPOINTER=true so checkpoints go through the core.",
        )
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
