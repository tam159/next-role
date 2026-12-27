"""Usage ledger SQL against the compose Postgres (``-m integration``).

Exercises what the unit tests stub out: table creation, the rolling-window
aggregates, the per-owner advisory lock + insert, and the report. Rows are
written under a unique owner and deleted afterwards.
"""

import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg
import pytest
from backend.agents import usage
from backend.agents.usage import TokenUsage
from dotenv import load_dotenv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

_REPO_ENV = Path(__file__).resolve().parents[2] / ".env"


@pytest.fixture
async def owner(monkeypatch) -> AsyncIterator[str]:
    """A fresh ledger owner under a 2-runs/day, $0.05/day limit; rows removed after."""
    load_dotenv(_REPO_ENV)
    if not os.environ.get("POSTGRES_URI"):
        pytest.skip("POSTGRES_URI not configured in .env")
    for name in ("QUOTA_RUNS_PER_WEEK", "QUOTA_USD_PER_WEEK", "QUOTA_GLOBAL_USD_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("QUOTA_RUNS_PER_DAY", "2")
    monkeypatch.setenv("QUOTA_USD_PER_DAY", "0.05")
    monkeypatch.setenv("QUOTA_MAX_CONCURRENT_RUNS", "0")
    name = f"it-usage-{uuid.uuid4()}"
    yield name
    async with await psycopg.AsyncConnection.connect(usage._conninfo(), autocommit=True) as conn:  # noqa: SLF001
        await conn.execute("DELETE FROM usage_ledger WHERE owner = %s", (name,))


async def test_run_limit_counts_and_then_refuses(owner):
    assert (await usage.check_and_record_run(owner, "run-1")).allowed
    assert (await usage.check_and_record_run(owner, "run-2")).allowed

    refused = await usage.check_and_record_run(owner, "run-3")

    assert refused.allowed is False
    assert refused.reason == "runs_day"
    assert refused.resets_at is not None
    report = await usage.usage_report(owner)
    assert report["blocked"] is True
    assert report["runs_left_today"] == 0


async def test_metered_spend_blocks_the_next_run(owner):
    assert (await usage.check_and_record_run(owner, "run-1")).allowed
    # 30k uncached Sonnet input tokens = $0.06, over the $0.05 daily allowance.
    await usage.record_model_usage(
        owner,
        "run-1",
        "claude-sonnet-5-5",
        TokenUsage(input_tokens=30_000),
    )

    refused = await usage.check_and_record_run(owner, "run-2")

    assert refused.reason == "usd_day"
    report = await usage.usage_report(owner)
    assert report["reason"] == "usd_day"
    assert report["runs_left_today"] == 1


async def test_runs_an_agent_starts_are_free_but_stop_at_the_spend_limit(owner):
    for n in range(3):
        started = await usage.check_and_record_run(owner, f"run-{n}", started_by_agent=True)
        assert started.allowed
    assert (await usage.usage_report(owner))["runs_left_today"] == 2

    usage_over_limit = TokenUsage(input_tokens=30_000)
    await usage.record_model_usage(owner, "run-0", "claude-sonnet-5-5", usage_over_limit)

    refused = await usage.check_and_record_run(owner, "run-4", started_by_agent=True)
    assert refused.reason == "usd_day"


async def test_a_message_queued_on_its_own_thread_is_not_a_parallel_run(owner):
    busy, other = str(uuid.uuid4()), str(uuid.uuid4())
    # A temp table shadows the real `run`, so no worker picks these rows up.
    async with (
        await psycopg.AsyncConnection.connect(usage._conninfo(), autocommit=True) as conn,  # noqa: SLF001
        conn.transaction(force_rollback=True),
    ):
        await conn.execute(
            "CREATE TEMP TABLE run (thread_id uuid, status text, metadata jsonb, "
            "created_at timestamptz DEFAULT now())",
        )
        for status in ("running", "pending"):
            await conn.execute(
                "INSERT INTO run (thread_id, status, metadata) "
                "VALUES (%s, %s, jsonb_build_object('owner', %s::text))",
                (busy, status, owner),
            )

        async def active(thread_id: str | None) -> int:
            stats = await usage._load_stats(conn, owner, active=True, thread_id=thread_id)  # noqa: SLF001
            return stats.active_runs

        # A background subagent on a thread of its own is not a second chat.
        await conn.execute(
            "INSERT INTO run (thread_id, status, metadata) VALUES (%s, 'running', "
            "jsonb_build_object('owner', %s::text, 'started_by_agent', true))",
            (str(uuid.uuid4()), owner),
        )

        assert await active(busy) == 0
        assert await active(other) == 1
        assert await active(None) == 1
