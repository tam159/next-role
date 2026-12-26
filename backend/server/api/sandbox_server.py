"""The sandbox entrypoint's API server."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

logger = logging.getLogger("server.api.sandbox_server")

LOG_CONFIG = Path("/api/logging.json")
STARTUP_POLL_SECS = 0.05


def configure_logging() -> None:
    """Configure logging from the image's logging.json, or like the executor if that file is missing."""
    if not LOG_CONFIG.exists():
        from server.api.executor.__main__ import _configure_logging  # noqa: PLC0415

        _configure_logging()


async def start_api_server() -> asyncio.Task[None] | None:
    """Start the API server on PORT.

    Return its task once it accepts requests, or None if it exits before that.
    """
    import uvicorn  # noqa: PLC0415

    server = uvicorn.Server(
        uvicorn.Config(
            "server.api.server:app",
            host=os.environ.get("LANGGRAPH_SERVER_HOST", ""),
            port=int(os.environ.get("PORT", "8000")),
            log_config=str(LOG_CONFIG) if LOG_CONFIG.exists() else None,
            access_log=False,
            timeout_graceful_shutdown=3600,
            timeout_keep_alive=int(os.environ.get("UVICORN_TIMEOUT_KEEP_ALIVE", "75")),
        ),
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        if serving.done():
            logger.error("API server exited before it started")
            return None
        await asyncio.sleep(STARTUP_POLL_SECS)
    return serving
