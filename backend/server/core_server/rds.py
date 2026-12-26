"""Redis client, key names and locks (Go: internal/redis, pubsub/redis KeyFormatter).

Key layout observed from the 0.19.1 server, unchanged in 0.20.7 (no REDIS_KEY_PREFIX):

    run:queue:threads                     ZSET  one "ticket" per thread with a due run
    run:queue                             LIST  wake-ups for workers blocked in Runs.Next
    run:{run_id}:running                  STR   worker heartbeat (EX 120)
    thread:{t}:cache                      STREAM every published event of the thread (replay)
    thread:{t}:events:v2                  STREAM structural events only, kept for a week (replay)
    run:{run_id}:deleted                  STR   the run's thread was deleted mid-run (EX 1 day)
    thread:{t}:run_offsets                HASH  run_id -> first stream id of that run
    thread:{t}:pub:{publisher_id}         STR   last seq published (idempotent retries)
    thread:{t}:last_sent                  STR   id of the last event readers will get
    thread:{t}:run:{r}:stream             CHAN  live events ({r} = "*" for thread-level events)
    thread:{t}:run:{r}:control            STR+CHAN  interrupt | rollback | done
    thread:{t}:run:{r}:control:reason     STR   human readable cancel reason
    migration:lock, run:sweep:v2, thread:sweep, store:sweep, checkpoint-delete   locks
    run:last_sweep, thread:last_sweep, store:last_sweep                          "recently done" markers
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as aioredis

from server.core_server import config

_client: aioredis.Redis | None = None
_p = config.REDIS_KEY_PREFIX
_PREFIX = f"{_p.rstrip(':')}:" if _p else ""


class keys:
    @staticmethod
    def queue_threads() -> str:
        return f"{_PREFIX}run:queue:threads"

    @staticmethod
    def queue_wake() -> str:
        return f"{_PREFIX}run:queue"

    @staticmethod
    def run_running(run_id) -> str:
        return f"{_PREFIX}run:{run_id}:running"

    @staticmethod
    def stream_cache(thread_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:cache"

    @staticmethod
    def thread_events(thread_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:events:v2"

    @staticmethod
    def run_deleted(run_id) -> str:
        return f"{_PREFIX}run:{run_id}:deleted"

    @staticmethod
    def thread_events_legacy(thread_id) -> str:
        # Pre-upgrade log (one serialized StreamEvent per entry); read-only now.
        return f"{_PREFIX}thread:{thread_id}:events"

    @staticmethod
    def run_offsets(thread_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:run_offsets"

    @staticmethod
    def publisher_seq(thread_id, publisher_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:pub:{publisher_id}"

    @staticmethod
    def last_sent(thread_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:last_sent"

    @staticmethod
    def channel_run_stream(thread_id, run_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:run:{run_id}:stream"

    @staticmethod
    def channel_run_control(thread_id, run_id) -> str:
        return f"{_PREFIX}thread:{thread_id}:run:{run_id}:control"

    @staticmethod
    def cache(key: str) -> str:
        return f"{_PREFIX}cache:{key}"

    @staticmethod
    def lock_migration() -> str:
        return f"{_PREFIX}migration:lock"

    @staticmethod
    def lock(name: str) -> str:
        return f"{_PREFIX}{name}"


def client() -> aioredis.Redis:
    global _client
    if _client is None:
        # socket_timeout must exceed the longest blocking command (BLPOP 5s in Runs.Next).
        _client = aioredis.from_url(
            config.REDIS_URI,
            max_connections=config.REDIS_MAX_CONNECTIONS,
            socket_timeout=30,
            socket_connect_timeout=10,
            health_check_interval=30,
        )
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


# Delete the lock only if we still own it (Go: lockReleaseLua).
_RELEASE = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
)


@asynccontextmanager
async def lock(key: str, *, ttl: int, wait: float = 0):
    """`SET key token NX EX ttl`; yields False when someone else holds it."""
    r = client()
    token = str(uuid.uuid4())
    deadline = asyncio.get_running_loop().time() + wait
    owned = False
    while True:
        owned = bool(await r.set(key, token, ex=ttl, nx=True))
        if owned or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.25)
    try:
        yield owned
    finally:
        if owned:
            try:
                await r.eval(_RELEASE, 1, key, token)
            except Exception:
                pass


async def recently_done(marker: str) -> bool:
    return bool(await client().exists(keys.lock(marker)))


async def mark_done(marker: str, ttl: int) -> None:
    await client().set(keys.lock(marker), "1", ex=ttl)
