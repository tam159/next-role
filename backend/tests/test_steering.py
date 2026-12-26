"""Messages sent with "Send now" join the active run between its steps."""

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from backend.agents import steering
from backend.agents.steering import SteeringMiddleware, steering_namespace
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.store.memory import InMemoryStore
from langgraph_sdk.errors import NotFoundError

if TYPE_CHECKING:
    from collections.abc import Callable

THREAD = "thread-1"
CONFIG: Any = {"configurable": {"thread_id": THREAD}}


def _not_found() -> NotFoundError:
    request = httpx.Request("POST", "http://api")
    return NotFoundError("gone", response=httpx.Response(404, request=request), body=None)


class _Runs:
    """The agent server's runs API, holding this thread's queued runs."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.taken: list[str] = []
        self.on_cancel: Callable[[str], None] = lambda _run_id: None

    def queue(self, run_id: str, text: str = "", **kwargs: Any) -> None:  # noqa: ANN401
        message = {"type": "human", "id": f"m-{run_id}", "content": text or run_id}
        self.rows[run_id] = {
            "run_id": run_id,
            "status": "pending",
            "created_at": f"2026-01-01T00:00:0{len(self.rows)}Z",
            "kwargs": {"input": {"messages": [message]}, "command": None, **kwargs},
        }

    async def get(self, thread_id: str, run_id: str) -> dict[str, Any]:
        assert thread_id == THREAD
        if run_id not in self.rows:
            raise _not_found()
        return self.rows[run_id]

    async def cancel(self, thread_id: str, run_id: str, *, params: dict[str, str]) -> None:
        assert thread_id == THREAD
        assert params == {"reason": "taken"}
        self.on_cancel(run_id)
        self.rows[run_id]["status"] = "interrupted"
        self.taken.append(run_id)


@pytest.fixture
def runs(monkeypatch) -> _Runs:
    fake = _Runs()
    monkeypatch.setattr(steering, "_server_client", lambda: SimpleNamespace(runs=fake))
    return fake


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


async def _mark(store: InMemoryStore, *run_ids: str) -> None:
    for run_id in run_ids:
        await store.aput(steering_namespace(THREAD), run_id, {"requested_at": "now"})


async def _marks(store: InMemoryStore) -> list[str]:
    return [item.key for item in await store.asearch(steering_namespace(THREAD))]


class _Model(GenericFakeChatModel):
    def bind_tools(self, *_: Any, **__: Any) -> _Model:  # noqa: ANN401
        return self


async def _run_agent(store: InMemoryStore, during_tool: Callable[[], Any]) -> list[str]:
    """Run model -> tool -> model, calling ``during_tool`` while the tool works."""

    @tool
    async def work() -> str:
        """Do the work."""
        await during_tool()
        return "tool finished"

    call = AIMessage(content="", tool_calls=[{"id": "c1", "name": "work", "args": {}}])
    agent = create_agent(
        _Model(messages=iter([call, AIMessage(content="answer")])),
        tools=[work],
        middleware=[SteeringMiddleware()],
        store=store,
    )
    result = await agent.ainvoke({"messages": [("user", "start")]}, CONFIG)
    return [f"{m.type}:{m.text}" for m in result["messages"]]


async def test_a_message_sent_during_a_tool_joins_after_it_finishes(runs, store):
    async def send() -> None:
        runs.queue("r1", "focus on Acme")
        await _mark(store, "r1")

    assert await _run_agent(store, send) == [
        "human:start",
        "ai:",
        "tool:tool finished",
        "human:focus on Acme",
        "ai:answer",
    ]
    assert runs.taken == ["r1"]
    assert await _marks(store) == []


async def test_an_unmarked_message_keeps_its_own_turn(runs, store):
    async def send() -> None:
        runs.queue("r1", "do this next")

    messages = await _run_agent(store, send)

    assert "human:do this next" not in messages
    assert runs.rows["r1"]["status"] == "pending"


async def test_messages_join_in_the_order_they_were_sent(runs, store):
    async def send() -> None:
        for run_id in ("zz-first", "aa-second"):
            runs.queue(run_id)
        await _mark(store, "aa-second", "zz-first")

    messages = await _run_agent(store, send)

    assert messages[3:5] == ["human:zz-first", "human:aa-second"]


async def test_a_run_that_already_started_is_left_alone(runs, store):
    """It got picked up between the lookup and the cancel, so it answers by itself."""

    def started(_run_id: str) -> None:
        raise _not_found()

    runs.on_cancel = started

    async def send() -> None:
        runs.queue("r1", "too late")
        await _mark(store, "r1")

    assert "human:too late" not in await _run_agent(store, send)


async def test_a_server_error_never_fails_the_run_or_reorders_messages(runs, store):
    def broken(_run_id: str) -> None:
        msg = "server is down"
        raise RuntimeError(msg)

    runs.on_cancel = broken

    async def send() -> None:
        runs.queue("r1")
        runs.queue("r2")
        await _mark(store, "r1", "r2")

    assert (await _run_agent(store, send))[-1] == "ai:answer"
    assert runs.taken == []
    assert sorted(await _marks(store)) == ["r1", "r2"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"command": {"resume": "yes"}},
        {"webhook": "https://example.com"},
        {"input": {"messages": [{"type": "human", "content": "x"}], "files": {}}},
        {"input": {"messages": [{"type": "ai", "content": "x"}]}},
        {"config": {"configurable": {"checkpoint_id": "cp-1"}}},
    ],
)
async def test_only_plain_user_messages_are_taken(runs, store, kwargs):
    async def send() -> None:
        runs.queue("r1", **kwargs)
        await _mark(store, "r1")

    await _run_agent(store, send)

    assert runs.taken == []
    assert await _marks(store) == []


async def test_a_mark_for_a_removed_message_is_cleaned_up(runs, store):
    async def send() -> None:
        await _mark(store, "removed")

    await _run_agent(store, send)

    assert await _marks(store) == []


def test_marks_are_scoped_to_the_caller(monkeypatch):
    monkeypatch.setattr(steering, "current_identity", lambda: "user-1")

    assert steering_namespace(THREAD) == ("user-1", "steering", THREAD)


def test_only_the_main_agent_is_steered(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    from backend.agents.career_agent import agents as career

    names = [m.name for m in career._SUBAGENT_DEFAULT_MIDDLEWARE]  # noqa: SLF001
    assert "SteeringMiddleware" not in names
    assert "SteeringMiddleware.before_model" in career.career_agent.nodes
