"""Run control channel + worker heartbeats (Go: `redisRunsController`).

`thread:{t}:run:{r}:control` is both a key and a pub/sub channel.  Cancelling a
running run sets the key to `interrupt`/`rollback` (so a worker that enters
late still sees it) and publishes the same word; the worker's `Runs.Enter`
stream relays it.  `Runs.MarkDone` sets it to `done`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from server.core_server import config, queue, rds, streamer

logger = logging.getLogger(__name__)
CONTROL_TTL_SECS = 300

# KEYS: control key, control channel, reason key.  ARGV: action, ttl, reason
_SIGNAL = """
redis.call('SET', KEYS[1], ARGV[1])
if ARGV[3] ~= '' then redis.call('SET', KEYS[3], ARGV[3]) else redis.call('DEL', KEYS[3]) end
local ttl = tonumber(ARGV[2])
if ttl and ttl > 0 then
  redis.call('EXPIRE', KEYS[1], ttl)
  if ARGV[3] ~= '' then redis.call('EXPIRE', KEYS[3], ttl) end
end
redis.call('PUBLISH', KEYS[2], ARGV[1])
return 1
"""


async def signal(thread_id: str, run_id: str, action: str, reason: str = "") -> None:
    key = rds.keys.channel_run_control(thread_id, run_id)
    await rds.client().eval(
        _SIGNAL,
        3,
        key,
        key,
        key + ":reason",
        action,
        CONTROL_TTL_SECS,
        reason or "",
    )


async def mark_done(thread_id: str, run_id: str) -> None:
    """Tell the worker's control listener and every stream reader the run is over."""
    await signal(thread_id, run_id, "done")
    await streamer.publish(thread_id, run_id, "control", b"done")


async def _reason(key: str) -> str:
    raw = await rds.client().get(key + ":reason")
    return raw.decode() if raw else ""


async def enter(thread_id: str, run_id: str) -> AsyncIterator[tuple[str, str]]:
    """Yields at most one (action, reason) for interrupt/rollback, then returns.

    While the worker holds this stream open the run is heartbeated, which is
    what the runs sweeper checks before declaring a run abandoned.
    """
    key = rds.keys.channel_run_control(thread_id, run_id)
    r = rds.client()
    await queue.touch_heartbeat(run_id)

    async def beat():
        while True:
            await asyncio.sleep(max(5, config.HEARTBEAT_TTL_SECS // 4))
            try:
                await queue.touch_heartbeat(run_id)
            except Exception:
                logger.exception("heartbeat failed run_id=%s", run_id)

    hb = asyncio.create_task(beat())
    pubsub = r.pubsub()
    try:
        await pubsub.subscribe(key)
        existing = await r.get(key)  # cancel requested before the worker entered
        if existing in (b"interrupt", b"rollback"):
            yield existing.decode(), await _reason(key)
            return
        while True:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=5.0)
            if msg is None:
                continue
            data = msg.get("data")
            if data in (b"interrupt", b"rollback"):
                yield data.decode(), await _reason(key)
                return
            if data == b"done":
                return
    finally:
        hb.cancel()
        with contextlib.suppress(Exception):
            await pubsub.aclose()


async def is_alive(run_id) -> bool:
    return bool(await rds.client().exists(rds.keys.run_running(run_id)))
