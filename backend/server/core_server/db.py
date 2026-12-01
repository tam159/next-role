"""Postgres access (Go: internal/persistence/db/postgres on pgx).

One autocommit pool; `tx()` opens an explicit transaction when several
statements must commit together (the Go repos wrap each RPC in begin/commit).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from server.core_server import config

_pool: AsyncConnectionPool | None = None


async def open_pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        if not config.POSTGRES_URI:
            raise RuntimeError("DATABASE_URI / POSTGRES_URI is not set")
        _pool = AsyncConnectionPool(
            config.POSTGRES_URI,
            min_size=config.POOL_MIN,
            max_size=config.POOL_MAX,
            kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None},
            open=False,
        )
        await _pool.open(wait=True, timeout=60)
    return _pool


def pool() -> AsyncConnectionPool:
    if _pool is None:
        raise RuntimeError("Postgres pool is not open")
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def conn():
    async with pool().connection() as c:
        yield c


@asynccontextmanager
async def tx():
    async with pool().connection() as c, c.transaction():
        yield c


async def fetch(sql: str, params: Any = None, *, c: AsyncConnection | None = None) -> list[dict]:
    if c is not None:
        cur = await c.execute(sql, params)
        return await cur.fetchall() if cur.description else []
    async with pool().connection() as c2:
        cur = await c2.execute(sql, params)
        return await cur.fetchall() if cur.description else []


async def fetchrow(
    sql: str,
    params: Any = None,
    *,
    c: AsyncConnection | None = None,
) -> dict | None:
    rows = await fetch(sql, params, c=c)
    return rows[0] if rows else None


async def execute(sql: str, params: Any = None, *, c: AsyncConnection | None = None) -> int:
    if c is not None:
        return (await c.execute(sql, params)).rowcount
    async with pool().connection() as c2:
        return (await c2.execute(sql, params)).rowcount
