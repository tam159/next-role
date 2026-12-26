"""Let a user steer a run that is already going, without cutting its work off.

A message sent during a run waits on the thread as a pending run. When the
user presses "Send now", the frontend marks that run in the KV store, and the
active run takes it right before its next model call: the pending run is
cancelled with the reason ``taken`` (so it never starts) and its messages join
the conversation. Tool calls and subagents in progress finish first.

Nothing can get lost by not being taken. A message that is never picked up,
because the model was already writing its final answer or because the server
could not be reached, is still a pending run, and starts when this one ends.

This follows the steering design of LangChain's Managed Deep Agents, which
open-source deepagents doesn't have. There a run asks to be taken with a
``steer`` flag in its metadata when it is created; here the mark is separate,
because the user can decide on a message that is already queued.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from backend.agents.career_agent.scope import current_identity, current_thread_id
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage, convert_to_messages
from langgraph_sdk.errors import NotFoundError

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage
    from langgraph.store.base import BaseStore
    from langgraph_sdk.client import LangGraphClient

logger = logging.getLogger(__name__)

#: First namespace segment of the marks; the thread id follows and the key is
#: the run id. The frontend writes them (``frontend/src/app/lib/steering.ts``).
STEERING_NAMESPACE = "steering"


def steering_namespace(thread_id: str) -> tuple[str, ...]:
    """Namespace of a thread's marks, under the caller's identity if there is one."""
    identity = current_identity()
    prefix = (identity,) if identity else ()
    return (*prefix, STEERING_NAMESPACE, thread_id)


@lru_cache(maxsize=1)
def _server_client() -> LangGraphClient:
    """Return a client for the agent server this code runs in.

    ``langgraph_sdk.get_client()`` finds the in-process server by its upstream
    module name, which this repo's server doesn't have. Requests skip custom
    auth, so callers must only pass the active run's own thread id.
    """
    import httpx
    from langgraph_sdk.client import LangGraphClient

    from server.api.asgi_transport import ASGITransport
    from server.api.server import app

    transport = ASGITransport(app, root_path="/noauth")
    return LangGraphClient(httpx.AsyncClient(base_url="http://api", transport=transport))


def _user_messages(run: dict[str, Any]) -> list[BaseMessage]:
    """Return a run's messages if it holds nothing but user messages, else ``[]``.

    An answer to an approval, a fork or a run with a webhook has to run by itself.
    """
    kwargs = run.get("kwargs") or {}
    run_input = kwargs.get("input")
    if kwargs.get("command") or kwargs.get("webhook"):
        return []
    if ((kwargs.get("config") or {}).get("configurable") or {}).get("checkpoint_id"):
        return []
    if not isinstance(run_input, dict) or set(run_input) != {"messages"}:
        return []
    messages = convert_to_messages(run_input["messages"])
    return messages if all(isinstance(m, HumanMessage) for m in messages) else []


async def _take(
    client: LangGraphClient,
    store: BaseStore,
    thread_id: str,
) -> list[BaseMessage]:
    """Claim the thread's marked runs, oldest first, and return their messages."""
    namespace = steering_namespace(thread_id)
    marks = await store.asearch(namespace, limit=50)
    pending: list[tuple[str, str, list[BaseMessage]]] = []
    for mark in marks:
        try:
            run = await client.runs.get(thread_id, mark.key)
        except NotFoundError:
            run = None
        messages = _user_messages(dict(run)) if run and run["status"] == "pending" else []
        if run and messages:
            pending.append((str(run["created_at"]), mark.key, messages))
        else:  # started, removed, or not steerable: the mark has no use any more
            await store.adelete(namespace, mark.key)

    taken: list[BaseMessage] = []
    for _, run_id, messages in sorted(pending, key=lambda item: item[0]):
        try:
            # Refused with a 404 unless the run is still pending, so a message
            # can't both join this run and start its own.
            await client.runs.cancel(thread_id, run_id, params={"reason": "taken"})
        except NotFoundError:
            continue
        except Exception:
            # Keep the order: later messages wait for this one.
            logger.warning("could not take queued run %s", run_id, exc_info=True)
            break
        taken.extend(messages)
        try:
            await store.adelete(namespace, run_id)
        except Exception:  # the next check drops it
            logger.debug("could not clear steering mark %s", run_id, exc_info=True)
    return taken


class SteeringMiddleware(AgentMiddleware):
    """Add messages the user sent with "Send now" before the next model call.

    Main agent only: a subagent works on the task it was given, and its caller
    reads the message once the subagent is done.
    """

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:  # noqa: ANN401, ARG002
        """Do nothing: the agent server only runs graphs through the async path."""
        return None

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:  # noqa: ANN401, ARG002
        """Take the marked runs, if any. Never fails the run."""
        thread_id = current_thread_id()
        if not thread_id or runtime.store is None:
            return None
        try:
            messages = await _take(_server_client(), runtime.store, thread_id)
        except Exception:
            logger.warning("steering check failed", exc_info=True)
            return None
        return {"messages": messages} if messages else None
