"""Lets ``langgraph_sdk.get_client()`` reach the server it runs in.

Without a URL, the SDK connects in process: it imports the server by its
upstream module name, which the packages here don't have. The import fails, and
the client is left with no app to call, so its first request raises. Calling
``configure_loopback_transports(app)`` at startup only helps clients made before
it, while libraries such as deepagents make theirs during a run.

``install`` registers the two names the SDK asks for. The app is looked up on
first use, because this runs before the server's own modules can be imported.
"""

import importlib
import sys
import types
from contextvars import ContextVar

from httpx import Request, Response

from server.api.asgi_transport import ASGITransport

_UPSTREAM = "langgraph_api"

_in_process: ContextVar[bool] = ContextVar("sdk_loopback_in_process", default=False)


def is_in_process_call() -> bool:
    """Whether the request being handled came from code running in this server.

    True only for SDK clients made without a URL, which agents use to start and
    follow other runs. A request from outside can't pass for one: unlike a header
    or metadata, this isn't part of the request.
    """
    return _in_process.get()


class LoopbackTransport(ASGITransport):
    """The transport of those clients. The app's task inherits the mark."""

    async def handle_async_request(self, request: Request) -> Response:
        token = _in_process.set(True)
        try:
            return await super().handle_async_request(request)
        finally:
            _in_process.reset(token)


class _ServerAlias(types.ModuleType):
    """Stands in for the server module; imports the real one when ``app`` is read."""

    def __getattr__(self, name: str) -> object:
        if name != "app":
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        return importlib.import_module("server.api.server").app


def install() -> None:
    """Register the upstream names, unless the upstream package is really there."""
    if _UPSTREAM in sys.modules:
        return
    # Without `__path__` these aren't packages, so any other submodule still fails
    # to import instead of loading a second copy of ours under the upstream name.
    upstream = types.ModuleType(_UPSTREAM)
    upstream.asgi_transport = types.ModuleType(f"{_UPSTREAM}.asgi_transport")
    upstream.asgi_transport.ASGITransport = LoopbackTransport
    sys.modules[_UPSTREAM] = upstream
    sys.modules[f"{_UPSTREAM}.server"] = _ServerAlias(f"{_UPSTREAM}.server")
