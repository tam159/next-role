"""Run queue (Go: internal/queue, `redisQueue`).

0.10.0 polled Postgres for pending runs (`SKIP LOCKED` over the whole table).
Since 0.19 it keeps a *ticket per thread* in a Redis sorted set instead:

    score = level * 1e13 + due_ms                      ticket that is due
    score = 32e13 + due_ms * 64 + (level + 32)         ticket not due yet (after_seconds)

`level` is the run priority (-5 most urgent .. 5), so a plain ZRANGEBYSCORE per
level band yields due threads in priority, then FIFO order.  `Runs.Next` pops
due thread ids, then claims at most one pending run per thread in Postgres --
which is what enforces "one running run per thread".  Workers with nothing to
do block on the `run:queue` wake list (BLPOP) instead of polling.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime

from server.core_server import config, db, rds, runstatus

logger = logging.getLogger(__name__)

BAND = 10**13
FUTURE = 32 * BAND
MOST_URGENT, LEAST_URGENT = -5, 5
MOVE_CAP = 500
WAKE_LIST_CAP = 500
LONG_POLL_SECS = 5

RUN_COLUMNS = (
    "run.run_id, run.thread_id, run.assistant_id, run.created_at, run.updated_at, run.status, "
    "run.metadata, run.kwargs, run.multitask_strategy, run.langsmith_session_name, "
    "run.cancel_reason, run.priority, run.attempts, run.drains, run.refused_resume, run.status_generation"
)

# Shared prologue: move tickets whose due time passed out of the "future" range
# back to their priority band, so they compare correctly with fresh tickets.
_PROMOTE = """
local BAND = 1e13
local FUTURE = 32 * BAND
local now = tonumber(ARGV[1])
local due = redis.call('ZRANGEBYSCORE', KEYS[1], FUTURE, FUTURE + now * 64 + 63, 'WITHSCORES', 'LIMIT', 0, ARGV[2])
for i = 1, #due, 2 do
  local offset = tonumber(due[i + 1]) - FUTURE
  local bits = offset % 64
  redis.call('ZADD', KEYS[1], (bits - 32) * BAND + (offset - bits) / 64, due[i])
end
"""

# KEYS: queue zset, wake list.  ARGV: now_ms, move_cap, min_level, max_level, score, member, ...
# ZADD LT keeps the most urgent / earliest ticket of a thread; then one worker is woken
# if anything is due.
_ENQUEUE = (
    _PROMOTE
    + """
redis.call('ZADD', KEYS[1], 'LT', unpack(ARGV, 5, #ARGV))
for level = tonumber(ARGV[3]), tonumber(ARGV[4]) do
  if #redis.call('ZRANGEBYSCORE', KEYS[1], level * BAND, level * BAND + now, 'LIMIT', 0, 1) > 0 then
    if redis.call('LLEN', KEYS[2]) < %d then redis.call('LPUSH', KEYS[2], '1') end
    break
  end
end
return 1
"""
    % WAKE_LIST_CAP
)

# KEYS: queue zset.  ARGV: now_ms, move_cap, limit, min_level, max_level
# Pops up to `limit` due thread ids, most urgent band first.
_POP_DUE = (
    _PROMOTE
    + """
local out = {}
local left = tonumber(ARGV[3])
for level = tonumber(ARGV[4]), tonumber(ARGV[5]) do
  if left <= 0 then break end
  local ids = redis.call('ZRANGEBYSCORE', KEYS[1], level * BAND, level * BAND + now, 'LIMIT', 0, left)
  for _, id in ipairs(ids) do
    redis.call('ZREM', KEYS[1], id)
    out[#out + 1] = id
  end
  left = left - #ids
end
return out
"""
)

# Claim the oldest due pending run of one thread unless the thread already has a
# running run.  0.20 claims a whole batch of threads in one statement; one at a time
# here gives the same result and is easier to follow.
_CLAIM = f"""
WITH locked AS (
    SELECT run_id FROM run
    WHERE run_id = (
        SELECT run_id FROM run
        WHERE thread_id = %(tid)s
          AND status = 'pending'
          AND created_at < clock_timestamp() + INTERVAL '25 milliseconds'
          AND NOT EXISTS (SELECT 1 FROM run r2 WHERE r2.thread_id = %(tid)s AND r2.status = 'running')
        ORDER BY created_at
        LIMIT 1
    )
    FOR UPDATE SKIP LOCKED
)
UPDATE run SET status = 'running', updated_at = NOW(), attempts = attempts + 1, {runstatus.BUMP}
FROM locked
WHERE run.run_id = locked.run_id AND run.status = 'pending'
RETURNING {RUN_COLUMNS}
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def ticket_score(priority: int, due_ms: int, now: int) -> int:
    level = max(MOST_URGENT, min(LEAST_URGENT, int(priority or 0)))
    if due_ms <= now:
        return level * BAND + due_ms
    return FUTURE + due_ms * 64 + (level + 32)


async def enqueue(tickets: list[tuple[str, datetime, int]]) -> None:
    """tickets: (thread_id, due_at, priority) -- one per thread with a pending run."""
    if not tickets:
        return
    now = now_ms()
    args: list = [now, MOVE_CAP, MOST_URGENT, LEAST_URGENT]
    for thread_id, due_at, priority in tickets:
        args += [ticket_score(priority, int(due_at.timestamp() * 1000), now), str(thread_id)]
    await rds.client().eval(_ENQUEUE, 2, rds.keys.queue_threads(), rds.keys.queue_wake(), *args)


async def enqueue_rows(rows: list[dict]) -> None:
    """rows carry thread_id, created_at, priority (Go: `runToEnqueueColumns`)."""
    await enqueue([(r["thread_id"], r["created_at"], r.get("priority") or 0) for r in rows])


async def _pop_due_threads(limit: int) -> list[str]:
    ids = await rds.client().eval(
        _POP_DUE,
        1,
        rds.keys.queue_threads(),
        now_ms(),
        MOVE_CAP,
        limit,
        MOST_URGENT,
        LEAST_URGENT,
    )
    return [i.decode() if isinstance(i, bytes) else i for i in ids or []]


async def _claim(limit: int) -> list[dict]:
    """Pop due tickets and claim one run per thread, until `limit` runs are claimed
    or no due ticket is left.  A ticket can be stale (run cancelled/deleted, thread
    busy), so one pop is not enough to conclude there is no work."""
    runs: list[dict] = []
    while len(runs) < limit:
        thread_ids = await _pop_due_threads(limit - len(runs))
        if not thread_ids:
            break
        for thread_id in thread_ids:
            row = await db.fetchrow(_CLAIM, {"tid": thread_id})
            if row is None:
                continue  # thread busy or nothing pending: its ticket is re-filed when that changes
            await touch_heartbeat(row["run_id"])
            await runstatus.publish([row])
            runs.append(row)
    return runs


async def touch_heartbeat(run_id) -> None:
    """A claimed run must heartbeat or the sweeper hands it to another worker."""
    await db.execute(
        "INSERT INTO run_heartbeat (run_id,heartbeat_at) VALUES (%s,NOW()) "
        "ON CONFLICT (run_id) DO UPDATE SET heartbeat_at = EXCLUDED.heartbeat_at",
        (run_id,),
    )
    await rds.client().set(rds.keys.run_running(run_id), "1", ex=config.HEARTBEAT_TTL_SECS)


async def next_runs(limit: int, wait: bool) -> list[dict]:
    """Go: `redisQueue.Next` -- claim due runs, long-polling up to 5s when idle."""
    limit = max(1, limit)
    runs = await _claim(limit)
    if runs or not wait:
        return runs
    # Wake tokens can be stale (a non-blocking Next already took the run), so keep
    # waiting until something is actually claimed or the poll window closes.
    deadline = time.monotonic() + LONG_POLL_SECS
    while (left := deadline - time.monotonic()) > 0.05:
        try:
            woke = await rds.client().blpop([rds.keys.queue_wake()], timeout=max(1, round(left)))
        except Exception:
            logger.exception("blpop on wake list failed")
            return []
        if not woke:
            break
        if runs := await _claim(limit):
            return runs
    return []


async def refile_delayed_without_level() -> int:
    """Sweeper hook (Go: refileWithoutLevelLua): legacy delayed tickets scored with a
    plain due time are moved into the future range at the default level."""
    script = """
local FUTURE = 32 * 1e13
local delayed = redis.call('ZRANGEBYSCORE', KEYS[1], '(' .. ARGV[1], '(10000000000000', 'WITHSCORES', 'LIMIT', 0, ARGV[2])
for i = 1, #delayed, 2 do
  redis.call('ZADD', KEYS[1], FUTURE + tonumber(delayed[i + 1]) * 64 + 32, delayed[i])
end
return #delayed / 2
"""
    return int(await rds.client().eval(script, 1, rds.keys.queue_threads(), now_ms(), MOVE_CAP))
