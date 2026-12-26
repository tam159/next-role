from __future__ import annotations

from typing import TYPE_CHECKING

from mcp.server.caching import CacheHint
from mcp.server.lowlevel import Server
from mcp.server.streamable_http import CONTENT_TYPE_SSE
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.datastructures import Headers

from server.api import __version__
from server.api.api.mcp._calls import ToolCallParams
from server.api.api.mcp._tools import AssistantTools
from server.api.config import HTTP_MAX_REQUEST_BODY_BYTES

if TYPE_CHECKING:
    import mcp_types as types
    from mcp.server.context import ServerRequestContext
    from starlette.types import Receive, Scope, Send

    from server.api.api.mcp._pauses import ToolResult

UNCACHED = CacheHint(ttl_ms=0, scope="private")
HTTP_WHITESPACE = b" \t"


async def _list_tools(
    ctx: ServerRequestContext,
    params: types.PaginatedRequestParams | None,
) -> types.ListToolsResult:
    return await AssistantTools.of(ctx).list(params.cursor if params else None)


async def _call_tool(ctx: ServerRequestContext, params: ToolCallParams) -> ToolResult:
    return await AssistantTools.of(ctx).call(params)


def _tools_declare_no_param_headers(_tool_name: str) -> None:
    return None


SERVER = Server(
    "LangGraph",
    version=__version__,
    cache_hints={"server/discover": UNCACHED, "tools/list": UNCACHED},
    get_tool_input_schema=_tools_declare_no_param_headers,
    on_list_tools=_list_tools,
)
SERVER.add_request_handler("tools/call", ToolCallParams, _call_tool)


async def serve(scope: Scope, receive: Receive, send: Send) -> None:
    trimmed = _with_trimmed_headers(scope)
    manager = StreamableHTTPSessionManager(
        SERVER,
        stateless=True,
        # An SSE response sends keepalive pings while a long tool call runs, so
        # proxies with idle timeouts don't cut it off before the result arrives.
        json_response=not _names_event_stream(Headers(scope=trimmed)),
        max_request_body_size=HTTP_MAX_REQUEST_BODY_BYTES,
    )
    async with manager.run():
        await manager.handle_request(trimmed, receive, send)


def _names_event_stream(headers: Headers) -> bool:
    for media_range in headers.get("accept", "").split(","):
        media_type, *params = (part.strip().lower() for part in media_range.split(";"))
        if media_type == CONTENT_TYPE_SSE and _quality(params) > 0:
            return True
    return False


def _quality(params: list[str]) -> float:
    for param in params:
        name, _, value = param.partition("=")
        if name.strip() == "q":
            try:
                return float(value.strip())
            except ValueError:
                return 0.0
    return 1.0


def _with_trimmed_headers(scope: Scope) -> Scope:
    return {
        **scope,
        "headers": [(name, value.strip(HTTP_WHITESPACE)) for name, value in scope["headers"]],
    }
