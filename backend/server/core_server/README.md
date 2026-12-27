# core_server — the gRPC data plane

The Python gRPC data plane for NextRole's agent server, built with `grpc.aio`, psycopg 3, and
redis-py. It is the **sole owner of persistence**: it applies the schema migrations at boot and
serves assistants, threads, runs, crons, checkpoints, the KV store, the run queue, and the
replayable event streams on port `50052`. The API server (`server/api`) opens no database or
Redis connection of its own.

The contract comes from the generated stubs in [`server/grpc_common/proto/`](../grpc_common/proto/).
Design notes — why the queue, streams, and checkpoints work the way they do — live in
[`backend/ARCHITECTURE.md`](../../ARCHITECTURE.md) §3–§6.

## Layout

| File | Role |
|---|---|
| `__main__.py` | startup order (Postgres → Redis → migrations → services → background jobs), service registration |
| `config.py` | environment → settings |
| `db.py` | psycopg pool (autocommit, dict rows) and SQL helpers |
| `migrations.py` | `schema_migrations` runner for `backend/storage/migrations/` |
| `rds.py` | Redis client, key names, `SET NX` locks |
| `queue.py` | per-thread ticket queue: scores, enqueue, claim, long-poll |
| `streamer.py` | event streams: one Lua publish (replay cache + live channel + structural log), replay, subscribe |
| `control.py` | cancel signals and worker heartbeats |
| `runstatus.py` | `run_status` events: every status change of a run, in commit order |
| `checkpoint.py` | checkpoints / blobs / writes, delta-channel history, deletion and copy |
| `convert.py` | protobuf ↔ row conversion and the auth-filter → SQL translation |
| `servers/*.py` | gRPC handlers and their SQL |
| `background.py` | sweepers: abandoned runs, thread TTL, store TTL, deferred checkpoint deletes |

## Services

| Service | RPCs | Notes |
|---|---|---|
| Assistants | 8/8 | versions, set-latest; search and count honour the caller's graph allowlist |
| Threads | 12/12 | derived status, TTL, copy, storage stats, thread stream |
| Runs | 18/18 | create, queue, publish/stream/enter, cancel, requeue, sweep |
| Crons | 8/8 | schedule + timezone via croniter |
| Checkpointer | 10/10 | includes native `GetDeltaChannelHistory` |
| Store | 1/1 (`Batch`) | get / put / delete / search by prefix / list namespaces |
| Cache, Admin | 2/2, 1/1 | Redis KV with TTL; `Admin.Truncate` (off when `ENABLE_ADMIN_APIS=false`) |
| Health | ✓ | standard gRPC health |

Not implemented, and rejected with `UNIMPLEMENTED` rather than silently degraded: store vector
search and indexing, and the `Orchestrator.Dispatch` multi-process mode.

**At-rest encryption is not implemented and not rejected.** The core ignores the encryption
context on requests, so with `LANGGRAPH_AES_KEY` or `LANGGRAPH_ENCRYPTION` set on the backend,
data is still stored in plaintext. Don't rely on either setting.

## How a run flows

```
POST /threads/{t}/runs/stream
  Runs.Stream{subscribe}        SUBSCRIBE thread:{t}:run:{r}:stream     (before the run exists)
  Runs.Create                   INSERT run (pending), thread → busy,
                                ZADD run:queue:threads <score> {t}, LPUSH run:queue   (wake a worker)
  Runs.Next (worker, blocked)   pop due thread ids → claim 1 pending run per thread → running
  Runs.Enter                    heartbeat (run:{r}:running, run_heartbeat) + listen on …:control
  Checkpointer.Put / PutWrites  checkpoints, checkpoint_blobs, checkpoint_writes
  Runs.Publish                  one Lua script: XADD thread:{t}:cache, PUBLISH to the live channel,
                                and XADD thread:{t}:events:v2 for structural events
  Threads.SetJointStatus        run → success/error/…, thread → idle/interrupted/error, next ticket
  (each status change above)    run_status {run_id, status} on the thread's stream
  Runs.MarkDone                 control=done, stream gets control/done → readers stop
```

## Authorization

Every request that carries auth filters is enforced here, in SQL — see
[`backend/ARCHITECTURE.md`](../../ARCHITECTURE.md) §8. When you touch a handler's query, keep
its `auth_filter_sql` clause: a row the caller does not own must stay `NOT_FOUND`, and nothing
may be subscribed, read, or adopted before that check. `tests/server/test_auth_filter_sql.py`
and `tests/server/test_core_ownership_gates.py` pin the translation and the gates.

## Run it

Compose starts it as the `core-server` service (same image as the backend, command
`python -m server.core_server`). It has **no hot reload**: after editing this package or
`server/grpc_common/`, run `docker compose restart core-server`.

| Variable | Default | |
|---|---|---|
| `CORE_SERVER_BIND` / `LSD_GRPC_SERVER_ADDRESS` | `0.0.0.0:50052` | listen address |
| `CORE_SERVER_POSTGRES_URI` / `DATABASE_URI` / `POSTGRES_URI` | — | required |
| `CORE_SERVER_REDIS_URI` / `REDIS_URI` | `redis://localhost:6379` | |
| `MIGRATIONS_PATH` | `backend/storage/migrations` | applied at startup |
| `DB_MIGRATION_BY_CORE_API` | `true` | set `false` to skip migrations |
| `ENABLE_ADMIN_APIS` | `true` | compose sets `false`: `Admin.Truncate` wipes every table |
| `POSTGRES_POOL_MAX_SIZE` / `CORE_SERVER_POOL_MIN` | 50 / 2 | Postgres pool bounds |
| `RESUMABLE_STREAM_TTL_SECONDS` | 120 | lifetime of the full replay cache |
| `THREAD_EVENTS_MAXLEN` / `THREAD_EVENTS_TTL_SECONDS` | 8192 / 604800 | bounds of the structural event log |
| `BG_JOB_HEARTBEAT` | 120 | seconds without a heartbeat before a running run is re-queued |
| `LOG_LEVEL` | `INFO` | |

## Behaviour worth knowing

- `Runs.Next` keeps claiming while tickets are stale (run cancelled, thread busy) and long-polls
  up to 5 s when idle, so a delayed run (`after_seconds`) can start up to 5 s late on an idle queue.
- `Runs.Create` locks the thread row (`FOR UPDATE`) so two concurrent creates cannot both pass
  the in-flight check.
- Checkpoints are written with plain `INSERT … ON CONFLICT`, one transaction per `Put`.
- Deleting a thread defers its checkpoint rows to `checkpoint_delete_queue`; a background worker
  removes them in batches.
- `thread:{t}:events` (without `:v2`) is the event log's previous format. Nothing writes it any
  more; `streamer._legacy_log` still reads it so threads from the week before the format change
  keep their history, and can be deleted once those keys have expired.
