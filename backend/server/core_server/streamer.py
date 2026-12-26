"""Run event streaming (Go: internal/pubsub/redis `redisStreamer`).

Every event a worker publishes is written twice, atomically, by one Lua script:

  * XADD to the per-thread stream `thread:{t}:cache` -- the durable copy, trimmed
    by time (TTL 120s by default), used to replay a run for late joiners;
  * PUBLISH on `thread:{t}:run:{r}:stream` -- the live copy, as a small frame
    `[version=1][len(stream_id):2][len(event):2][stream_id][event][message]`.

Because both happen in one script, a reader that subscribes first and replays
second sees every event exactly once after de-duplicating on the stream id.
A `control`/`done` event ends a run's stream.

The same script also appends **structural** events to a second, long-lived
per-thread log (`thread:{t}:events:v2`, same entry id as the cache copy).  The
120 s cache is enough to resume a dropped connection, but a thread reopened
later -- or a long run whose client rotates its stream -- needs the tool,
values and lifecycle events of earlier subagents to rebuild their activity.
Chunked message streams (`messages`, `messages/partial|<ns>`) are deliberately
left out: measured on a real multi-subagent run they were ~8.1k of 8.2k entries
and 95% of 66 MB, which flooded a capped log until the earliest subagents'
events were trimmed.  Message prose hydrates from thread state instead.
Deleting a thread drops this log at once, and a run still executing on it can no
longer write there (`drop_thread_log`): a deleted conversation must not linger
for a week.
`replay_thread` merges the two for `Threads.Stream`; `Runs.Stream` only ever
needs the cache.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from server.core_server import config, rds

logger = logging.getLogger(__name__)

# KEYS: cache stream, run offsets hash, publisher seq key, last-sent key, live channel, structural log,
#       "thread deleted" marker of the run
# ARGV: message, event, ttl_secs, run_id, seq ("" = no publisher), last_sent_ttl ("" = hidden event),
#       structural ("1" = also append to the structural log), log maxlen, log ttl_secs
_PUBLISH = """
local seq = tonumber(ARGV[5])
if seq then
  local last = tonumber(redis.call('GET', KEYS[3]))
  if last and last >= seq then return 0 end   -- retried publish: already stored
end
local id = redis.call('XADD', KEYS[1], '*', 'run_id', ARGV[4], 'event', ARGV[2], 'message', ARGV[1])
local last_sent_ttl = tonumber(ARGV[6])
if last_sent_ttl then redis.call('SET', KEYS[4], id, 'EX', last_sent_ttl) end
if ARGV[4] ~= '' and ARGV[4] ~= '*' then redis.call('HSETNX', KEYS[2], ARGV[4], id) end
local ttl = tonumber(ARGV[3])
if seq then
  if ttl and ttl > 0 then redis.call('SET', KEYS[3], ARGV[5], 'EX', ttl) else redis.call('SET', KEYS[3], ARGV[5]) end
end
if ARGV[7] == '1' and redis.call('EXISTS', KEYS[7]) == 0 then
  -- Same id as the cache entry, so merged replays de-duplicate exactly.  The id
  -- can only be rejected if the clock stepped back past the log's newest entry;
  -- an auto id then keeps the event at the cost of one duplicate on replay.
  local ok = redis.pcall('XADD', KEYS[6], 'MAXLEN', '~', ARGV[8], id, 'run_id', ARGV[4], 'event', ARGV[2], 'message', ARGV[1])
  if type(ok) == 'table' and ok.err then
    redis.call('XADD', KEYS[6], 'MAXLEN', '~', ARGV[8], '*', 'run_id', ARGV[4], 'event', ARGV[2], 'message', ARGV[1])
  end
  redis.call('EXPIRE', KEYS[6], ARGV[9])
end
if ttl and ttl > 0 then
  local t = redis.call('TIME')
  local min_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000) - ttl * 1000
  if min_ms < 0 then min_ms = 0 end
  redis.call('XTRIM', KEYS[1], 'MINID', min_ms)
  redis.call('EXPIRE', KEYS[1], ttl)
  redis.call('EXPIRE', KEYS[2], ttl)
end
if redis.call('PUBSUB', 'NUMSUB', KEYS[5])[2] + redis.call('PUBSUB', 'NUMPAT') > 0 then
  local function u16(x) return string.char(math.floor(x / 256)) .. string.char(x % 256) end
  redis.call('PUBLISH', KEYS[5], string.char(1) .. u16(#id) .. u16(#ARGV[2]) .. id .. ARGV[2] .. ARGV[1])
end
return id
"""

# Outlives any run still executing on a deleted thread: its worker is told to stop.
_RUN_DELETED_TTL_SECS = 24 * 3600

Event = tuple[str, str, bytes, str]  # (stream_id, event, message, run_id)


def _s(v) -> str:
    return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)


def id_key(stream_id: str) -> tuple[int, int]:
    ms, _, n = stream_id.partition("-")
    try:
        return int(ms), int(n or 0)
    except ValueError:
        return (0, 0)


def is_done(event: str, message: bytes) -> bool:
    return event == "control" and message == b"done"


def is_structural(event: str, message: bytes) -> bool:
    """Whether an event belongs in the long-lived per-thread log.

    Everything except chunked message streams.  The base type strips the
    namespace suffix (`|tools:<id>`) and the kind suffix (`/partial`): chunk
    events are `messages/partial|<ns>` on the wire, not bare `messages`.  Of
    the `control` events only a run's `done` marker is kept (the thread stream
    surfaces it as `run_done`); checkpoint markers are never replayed.
    """
    if event == "control":
        return message == b"done"
    return event.split("|", 1)[0].split("/", 1)[0] != "messages"


async def publish(
    thread_id: str,
    run_id: str | None,
    event: str,
    message: bytes,
    *,
    publisher_id: str = "",
    seq: int | None = None,
) -> str | None:
    """Go: `redisStreamer.Publish`.  `run_id=None` publishes a thread-level event ("*")."""
    if not event:
        raise ValueError("event type cannot be empty")
    rid = run_id or "*"
    # `control` events other than `done` (e.g. "ckpt:<id>:<n>" markers) are stored
    # but never count as "sent to readers".
    hidden = event == "control" and message != b"done"
    k = rds.keys
    res = await rds.client().eval(
        _PUBLISH,
        7,
        k.stream_cache(thread_id),
        k.run_offsets(thread_id),
        k.publisher_seq(thread_id, publisher_id),
        k.last_sent(thread_id),
        k.channel_run_stream(thread_id, rid),
        k.thread_events(thread_id),
        k.run_deleted(rid),
        message,
        event,
        config.STREAM_TTL_SECS,
        rid,
        "" if seq is None or not publisher_id else seq,
        "" if hidden else config.STREAM_LAST_SENT_TTL_SECS,
        "1" if is_structural(event, message) else "0",
        config.THREAD_EVENTS_MAXLEN,
        config.THREAD_EVENTS_TTL_SECS,
    )
    return _s(res) if res else None


def decode_frame(data: bytes) -> tuple[str, str, bytes] | None:
    if len(data) < 5 or data[0] != 1:
        return None
    id_len = int.from_bytes(data[1:3], "big")
    ev_len = int.from_bytes(data[3:5], "big")
    p = 5
    return (
        data[p : p + id_len].decode(),
        data[p + id_len : p + id_len + ev_len].decode(),
        data[p + id_len + ev_len :],
    )


def run_id_from_channel(channel) -> str:
    # thread:{t}:run:{r}:stream
    parts = _s(channel).split(":")
    return parts[-2] if len(parts) >= 2 else ""


async def replay(thread_id: str, run_id: str | None, after: str | None) -> list[Event]:
    """Read stored events (Go: `ReplayCachedEvents`).

    `after="-"`/None replays from the run's first event (run offsets hash);
    otherwise strictly after the given stream id.  `run_id=None` replays the
    whole thread.
    """
    r = rds.client()
    if after and after not in ("-", "0"):
        start = "(" + after
    elif run_id is not None:
        first = await r.hget(rds.keys.run_offsets(thread_id), run_id)
        if first is None:
            return []
        start = _s(first)
    else:
        start = "-"
    return [
        ev
        async for ev in _scan(rds.keys.stream_cache(thread_id), start)
        if run_id is None or ev[3] == run_id
    ]


async def _scan(key: str, start: str, page: int = 100) -> AsyncIterator[Event]:
    """Every entry of a Redis stream from `start` on, oldest first."""
    r = rds.client()
    while True:
        entries = await r.xrange(key, start, "+", count=page)
        for sid, fields in entries:
            f = {_s(k): v for k, v in fields.items()}
            yield (
                _s(sid),
                _s(f.get("event", b"")),
                bytes(f.get("message", b"")),
                _s(f.get("run_id", b"")),
            )
        if len(entries) < page:
            return
        start = "(" + _s(entries[-1][0])


def merge_replay(log: list[Event], cache: list[Event]) -> list[Event]:
    """Union of the structural log and the recent cache, oldest first.

    An event stored in both carries the same id, so the union is exact; where
    the two disagree the cache entry wins (it is the copy live readers saw).
    """
    by_id = {ev[0]: ev for ev in log}
    by_id.update((ev[0], ev) for ev in cache)
    return sorted(by_id.values(), key=lambda ev: id_key(ev[0]))


async def replay_thread(thread_id: str, after: str | None) -> list[Event]:
    """Replay a whole thread for `Threads.Stream`: structural history from the
    week-long log plus everything (message chunks included) still in the cache.

    The log is read **before** the cache.  A reader resumes live delivery after
    the newest replayed id, so anything published while replay is in progress
    must be in the last read; the cache holds every event, the log does not.
    """
    start = "(" + after if after and after not in ("-", "0") else "-"
    log = [ev async for ev in _scan(rds.keys.thread_events(thread_id), start, page=256)]
    legacy = await _legacy_log(thread_id, start)
    cache = await replay(thread_id, None, after)
    return merge_replay(legacy + log, cache)


async def _legacy_log(thread_id: str, start: str) -> list[Event]:
    """Entries of the pre-upgrade structural log (`thread:{t}:events`, one
    serialized StreamEvent per entry).  Nothing writes it any more and its keys
    expire within a week of the upgrade; this reader can be deleted after that.
    """
    from server.grpc_common.proto import core_api_pb2 as pb  # noqa: PLC0415

    out: list[Event] = []
    try:
        r = rds.client()
        key = rds.keys.thread_events_legacy(thread_id)
        while True:
            entries = await r.xrange(key, start, "+", count=256)
            for sid, fields in entries:
                data = next((v for k, v in fields.items() if _s(k) == "d"), None)
                if not isinstance(data, (bytes, bytearray)):
                    continue
                ev = pb.StreamEvent()
                ev.ParseFromString(bytes(data))
                out.append(
                    (
                        _s(sid),
                        ev.event_type,
                        bytes(ev.message),
                        ev.run_id if ev.HasField("run_id") else "",
                    ),
                )
            if len(entries) < 256:
                break
            start = "(" + _s(entries[-1][0])
    except Exception:
        logger.exception("failed to read legacy event log thread_id=%s", thread_id)
        return []
    return out


class Subscription:
    """Live pub/sub reader for one run, or for a whole thread (`run_id=None`)."""

    def __init__(self, thread_id: str, run_id: str | None):
        self.thread_id, self.run_id = thread_id, run_id
        self._pubsub = rds.client().pubsub()

    async def open(self) -> None:
        if self.run_id is None:
            await self._pubsub.psubscribe(rds.keys.channel_run_stream(self.thread_id, "*"))
        else:
            await self._pubsub.subscribe(rds.keys.channel_run_stream(self.thread_id, self.run_id))

    async def close(self) -> None:
        try:
            await self._pubsub.aclose()
        except Exception:
            pass

    async def events(self, idle_timeout: float = 5.0) -> AsyncIterator[Event | None]:
        """Yields events; yields None after `idle_timeout` seconds of silence so the
        caller can check whether the run is still alive."""
        while True:
            try:
                msg = await self._pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=idle_timeout,
                )
            except asyncio.CancelledError:
                raise
            if msg is None:
                yield None
                continue
            data = msg.get("data")
            if not isinstance(data, (bytes, bytearray)):
                continue
            frame = decode_frame(bytes(data))
            if frame is None:
                continue
            yield (frame[0], frame[1], frame[2], run_id_from_channel(msg.get("channel", b"")))


async def bounds(thread_id: str) -> tuple[str | None, str | None]:
    """(oldest stored event, newest id issued) of a thread's stream; None when unknown.

    Once the stored events expired, `last_sent` still tells what the last id was.
    """
    r = rds.client()
    cache = rds.keys.stream_cache(thread_id)
    first = await r.xrange(cache, "-", "+", count=1)
    last = await r.xrevrange(cache, "+", "-", count=1)
    ids = [_s(last[0][0])] if last else []
    if sent := await r.get(rds.keys.last_sent(thread_id)):
        ids.append(_s(sent))
    return (_s(first[0][0]) if first else None), (max(ids, key=id_key) if ids else None)


async def run_offsets(thread_id: str) -> dict[str, str]:
    """Run id -> id of the run's first stored event.  Read it after `bounds`, so a run
    missing here has no event at or before the newest id."""
    return {
        _s(k): _s(v)
        for k, v in (await rds.client().hgetall(rds.keys.run_offsets(thread_id))).items()
    }


async def drop_thread_log(thread_id: str, running: list[str]) -> None:
    """Drop the week-long log of a deleted thread whose `running` runs have not stopped yet.

    The 120 s cache stays, so their workers can publish the end and readers can
    read it.  The markers come first: a publish that beats them is removed with
    the log, and any later one skips it.
    """
    k = rds.keys
    r = rds.client()
    for run_id in running:
        await r.set(k.run_deleted(run_id), 1, ex=_RUN_DELETED_TTL_SECS)
    await r.unlink(k.thread_events(thread_id), k.thread_events_legacy(thread_id))


async def delete_cached_events(thread_id: str) -> None:
    k = rds.keys
    await rds.client().unlink(
        k.stream_cache(thread_id),
        k.run_offsets(thread_id),
        k.last_sent(thread_id),
        k.thread_events(thread_id),
        k.thread_events_legacy(thread_id),
    )
