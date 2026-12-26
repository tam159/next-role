from starlette.exceptions import HTTPException
from starlette.routing import BaseRoute

from server.api.feature_flags import PREFER_GRPC_CHECKPOINTER
from server.api.grpc.ops import Threads
from server.api.route import ApiRequest, ApiResponse, ApiRoute
from server.api.runtime.retry import retry_db
from server.api.sse import EventSourceResponse
from server.api.transcript.builder import build_page
from server.api.transcript.codec import decode_cursor, decode_position
from server.api.transcript.reader import transcript_stream
from server.api.utils import validate_uuid
from server.runtime.database import connect

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
FORMATS = ("items", "messages")


def _limit(raw: str | None) -> int:
    if raw is None:
        return DEFAULT_LIMIT
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        raise HTTPException(
            status_code=422,
            detail=f"limit must be between 1 and {MAX_LIMIT}",
        )
    return limit


@retry_db
async def get_thread_transcript(request: ApiRequest):
    """List a thread's conversation as turns, newest first."""
    thread_uuid = validate_uuid(
        request.path_params["thread_id"],
        "Invalid thread ID: must be a UUID",
    )
    thread_id = str(thread_uuid)
    params = request.query_params
    limit = _limit(params.get("limit"))
    output = params.get("format") or "items"
    if output not in FORMATS:
        raise HTTPException(
            status_code=422,
            detail="format must be 'items' or 'messages'",
        )
    cursor = decode_cursor(params["cursor"], thread_id) if params.get("cursor") else None
    auth_filters, bounds = await Threads.Stream.check_thread_stream_bounds(thread_uuid)
    async with connect(supports_core_api=PREFER_GRPC_CHECKPOINTER) as conn:
        page = await build_page(
            conn,
            thread_id,
            auth_filters=auth_filters,
            latest=bounds.latest,
            limit=limit,
            cursor=cursor,
            as_messages=output == "messages",
        )
    return ApiResponse(page)


async def join_transcript_stream(request: ApiRequest, thread_id: str, modes: list[str]):
    """``GET /threads/{id}/stream?stream_modes=transcript``."""
    params = request.query_params
    if set(modes) != {"transcript"}:
        raise HTTPException(
            status_code=422,
            detail="stream_modes=transcript can't be combined with other modes",
        )
    thread_id = str(validate_uuid(thread_id, "Invalid thread ID: must be a UUID"))
    after = request.headers.get("last-event-id") or params.get("after")
    if after:
        decode_position(after, thread_id)
    auth_filters, bounds = await Threads.Stream.check_thread_stream_bounds(
        validate_uuid(thread_id, None),
        run_offsets=True,
    )
    query = f"?{request.url.query}" if request.url.query else ""
    return EventSourceResponse(
        transcript_stream(
            thread_id,
            after=after,
            auth_filters=auth_filters,
            bounds=bounds,
        ),
        headers={"Location": f"/threads/{thread_id}/stream{query}"},
    )


transcript_routes: list[BaseRoute] = [
    ApiRoute(
        "/threads/{thread_id}/transcript",
        endpoint=get_thread_transcript,
        methods=["GET"],
    ),
]
