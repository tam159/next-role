# Backend Architecture — the NextRole Agent Server

NextRole's backend ships its **own self-hosted agent server**: an ASGI application that
implements the LangGraph Server API (assistants, threads, runs, store, crons, MCP, A2A, and
the v2 event-streaming protocol spoken by `@langchain/langgraph-sdk` clients) and executes
the agents in-process. This document explains what lives where, how the pieces talk to each
other, and what to know before touching any of it.

## Table of contents

1. [TL;DR & topology](#1-tldr--topology)
2. [Package layout](#2-package-layout)
3. [The two-plane design](#3-the-two-plane-design)
4. [The run queue](#4-the-run-queue)
5. [Streaming](#5-streaming)
6. [Schema & migrations](#6-schema--migrations)
7. [Configuration knobs](#7-configuration-knobs)
8. [Authentication & multi-user](#8-authentication--multi-user)
9. [Known limitations](#9-known-limitations)
10. [Production sketch](#10-production-sketch)
11. [Maintenance: generated code, pins & tests](#11-maintenance-generated-code-pins--tests)

---

## 1. TL;DR & topology

One image (`backend/Dockerfile`, `python:3.14-slim` + uv), two compose services:

- **`backend`** — `uvicorn server.api.server:app` on container **:8000** (host
  `${LANGGRAPH_LOCAL_PORT}`). HTTP + SSE + WebSocket API, auth (noop by default; custom
  JWT auth when `LANGGRAPH_AUTH` is set — see §8), validation,
  **and graph execution**: an embedded worker pool (`N_JOBS_PER_WORKER`, default 10) claims
  queued runs and executes the agents in-process. Stateless, and **holds no database or
  Redis connection for the agent server** — every read and write goes through core-server.
- **`core-server`** — `python -m server.core_server`, gRPC on **:50052** (internal only, no host
  port). The **data plane and sole owner of persistence**: it applies the schema migrations
  at boot and serves assistants / threads / runs / crons, **checkpoints**, the KV **store**,
  the run queue, and the replayable event streams. The backend refuses to finish boot until
  this is reachable (`server/api/runtime/lifespan.py` awaits `wait_until_grpc_ready()`).
- **`postgres`** (pgvector/pg18) — durable system of record: assistants, threads, runs,
  checkpoints, the KV `store` (DeepAgents' StoreBackend), crons.
- **`redis`** — run-queue tickets, streaming bus + replay logs, control signals, heartbeats,
  locks. Holds **no durable truth**: wiping it loses in-flight streams and replay history,
  never data (pending runs are re-ticketed from Postgres by the sweeper, §4).
- **`object-store`** (SeaweedFS, S3 API on :8333 / host `${OBJECT_STORE_LOCAL_PORT}`) — binary
  artifacts (uploads + rendered PDFs) under deterministic keys
  (`users/default/career_agent/<area>/<relpath>`). The backend serves them over HTTP via a
  small **files API** (`backend/agents/files_api.py`) mounted through the server's
  `LANGGRAPH_HTTP` custom-app hook — no edits inside `server/`. In the cloud, swap the
  endpoint for S3 / GCS / Azure via `OBJECT_STORE_*` env (`obstore` client).

```mermaid
graph TB
    FE["frontend (Next.js)<br/>:${FRONTEND_LOCAL_PORT} → 3000"]
    subgraph image["next-role-backend:local (one image, two commands)"]
        BE["backend<br/>uvicorn server.api.server:app :8000<br/>HTTP · SSE · WS · runs career_agent"]
        CS["core-server<br/>python -m server.core_server :50052<br/>gRPC data plane"]
    end
    PG[("postgres (pgvector/pg18)<br/>system of record")]
    RD[("redis<br/>queue tickets · streams · locks")]
    OS[("object-store (SeaweedFS)<br/>S3 API · binary artifacts")]
    FE -->|"HTTP/SSE/WS + /files/* :${LANGGRAPH_LOCAL_PORT}"| BE
    BE -->|"gRPC: metadata · checkpoints · store<br/>queue · streams"| CS
    CS -->|"SQL + migrations"| PG
    CS --> RD
    BE -. "usage ledger only<br/>(agents/usage.py)" .-> PG
    BE -. "obstore S3 client<br/>(agent backend + files API)" .-> OS
```

The frontend talks to the backend **directly** (no Next.js proxy):
`@langchain/langgraph-sdk` `Client` for REST, `@langchain/react` `useStream` for v2 streaming.

**Hot reload:** the `backend` service runs uvicorn `--reload` over the bind-mounted source, so
edits under `backend/` (agents and server packages alike) restart the server.
**`core-server` does not hot-reload** — after editing `backend/server/core_server/` or
`backend/server/grpc_common/`, run `docker compose restart core-server`.

## 2. Package layout

| Package | LOC (approx) | Role |
|---|---|---|
| `server/api/` | 55k | The ASGI server: routes (assistants/threads/runs/store/crons/mcp/a2a), auth, streaming, graph loading, worker, the gRPC client + ops layer (`grpc/`), and the shared runtime modules (`runtime/`: lifespan, queue loop, retry, metrics, store/checkpoint clients) |
| `server/runtime/` | 70 | Edition router — five stubs (`checkpoint`, `database`, `encryption`, `routes`, `store`) that replace themselves in `sys.modules` with the `server.runtime_<edition>` module named by `LANGGRAPH_RUNTIME_EDITION`. Everything else (lifespan, queue, retry, metrics) is imported from `server.api.runtime` directly. Only `postgres` is supported |
| `server/runtime_postgres/` | 110 | The Postgres edition: five thin modules (`checkpoint`, `database`, `encryption`, `routes`, `store`) that re-export the core-backed implementations. No pool, no SQL |
| `server/grpc_common/` | 7k | Generated protobuf/gRPC stubs (`proto/`, **do not edit or lint** — see §11) + proto↔python conversion + the `GrpcCheckpointer` / `GrpcStore` clients |
| `server/core_server/` | 5k | The gRPC data plane: migrations, SQL, run queue, streams, checkpoints, store, sweepers; imports only `grpc_common` |

Plus `storage/migrations/` (the consolidated baseline `000001_init.up.sql` and numbered
follow-ups) at the backend root, and — inside `server/` — `logging.json` (uvicorn log config; references
`server.api.logging.Formatter`) and `openapi.json`, which is **read at import time** from the
directory containing `api/`, i.e. `backend/server/`
(`server/api/validation.py`, `Path(__file__).parent.parent / "openapi.json"`). Moving either
the package or the file breaks server startup.

Naming: everything platform-side lives under the single `server` package (`server.api`,
`server.runtime`, …), keeping the backend root two-concept — `agents/` (the product) and
`server/` (the platform) — and giving every tooling scope one prefix. These are application
packages resolved via `PYTHONPATH=/deps/next-role/backend`, never published to PyPI.
Environment variables keep their `LANGGRAPH_*` / `LANGSERVE_*` names for compatibility with
the LangGraph SDK ecosystem.

The server carries **no license machinery** — NextRole is open source;
`server/api/metadata.py`'s `current_plan()` returns `"enterprise"` so every feature tier is
always on. It also sends **no usage telemetry**: the periodic metadata loop and the
self-hosted log/metric exporters are no-ops (`metadata.py`, `self_hosted_logs.py`,
`self_hosted_metrics.py`). Opt-in exporters you configure yourself (OTLP traces, Prometheus
scrape at `/metrics`) are untouched.

## 3. The two-plane design

Everything pivots on `server/api/feature_flags.py`: `LANGGRAPH_RUNTIME_EDITION=postgres`
makes `IS_POSTGRES_OR_GRPC_BACKEND` true, and every HTTP handler then imports its ops layer
from `server.api.grpc.ops` (thin gRPC clients) instead of in-process ops.

The split is **total**: core-server is the only process that opens a Postgres or Redis
connection for the agent server. Two flags pin that, and both are the only supported
values (compose sets them explicitly):

- `PREFER_GRPC_CHECKPOINTER=true` — checkpoints go through `GrpcCheckpointer`
  (`server/grpc_common/checkpointer.py`) to the core's `Checkpointer` service, and the KV
  store through `GrpcStore` to its `Store` service. There is no direct-to-Postgres
  checkpointer in this server; asking for one raises (`server/runtime_postgres/checkpoint.py`).
- `DB_MIGRATION_BY_CORE_API=true` — the core applies the migrations (§6) and the backend
  needs no `REDIS_URI`.

Checkpoint values are serialized by the backend and travel as opaque `(type, bytes)` pairs;
the core never needs the agents' classes. It only inspects the msgpack type byte to decide
whether a channel value is an inline primitive (kept in the `checkpoints` row) or a blob
(`checkpoint_blobs`, written once per channel version and shared by every checkpoint that
still points at it).

**Delta channels.** DeepAgents keeps `messages` and `files` on `DeltaChannel`s: most
checkpoints store only the writes that changed the value, and every ~50th a full snapshot.
Rebuilding the value at a checkpoint therefore needs the nearest ancestor snapshot plus
every write since — on **every** state read. The core serves that natively
(`Checkpointer.GetDeltaChannelHistory`, `server/core_server/checkpoint.py`) in two queries:
a paged, metadata-only walk from the target down, then one targeted fetch of the chain
writes and seed blobs. Without it the client would fall back to one `GetTuple` round trip
per ancestor checkpoint. The walk's state machine is `langgraph-checkpoint-postgres`'s
private stage-1 helpers — see §11 for the contract that pins.

Auth note: because core-server is the sole owner of the SQL, it is also where per-user
authorization is *enforced* (translating the auth handlers' filters into SQL WHERE clauses —
§8). The backend-side ops layer only *computes* those filters. Checkpointer and Store RPCs
carry no filters: thread state/history is gated by the filtered `Threads.Get` the API issues
first, and store isolation is a namespace property the `@auth.on.store` handler provides (§8).

Why a separate data plane at all: bounded Postgres connections (N backend replicas share a
few core-server pools instead of N pools), and one owner for correctness-critical logic —
the atomic run claim, assistant versioning, joint run+thread status transitions.

The one exception to "backend holds no DB connection" is product code, not the server:
`backend/agents/usage.py` (usage ledger + quotas) connects with `POSTGRES_URI` when a
`QUOTA_*` limit is set.

## 4. The run queue

**"Runs of record in Postgres, one ticket per thread in Redis."** A run is a row in `run`
with `status='pending'` — created in the same transaction that flips the thread to `busy`.
The queue itself is a Redis sorted set, `run:queue:threads`, holding **one ticket per
thread** that has a due run (`server/core_server/queue.py`):

- A ticket's score encodes priority and due time (`level × 10¹³ + due_ms`, `level` from −5
  most urgent to 5), so a range scan per priority band yields due threads in priority, then
  FIFO order. Runs scheduled for later (`after_seconds`) sit in a separate "future" range
  and are promoted when due.
- `Runs.Create` files the ticket and pushes one wake-up onto the `run:queue` list.

Workers never poll in a tight loop:

1. The backend's queue loop (`server/api/runtime/queue.py`) waits for a free concurrency
   slot, then calls `Runs.Next(wait=True, limit=free_slots)` over gRPC.
2. core-server pops due tickets and, per thread, claims the oldest due pending run in
   Postgres — `UPDATE run SET status='running', attempts = attempts + 1 ...` under
   `FOR UPDATE SKIP LOCKED`, and only if the thread has no running run. That claim is what
   enforces "one running run per thread".
3. Nothing due → it parks on `BLPOP run:queue` for up to 5 s.

While a run executes, the worker holds a `Runs.Enter` stream open: the core heartbeats on
its behalf (`run_heartbeat` row + a `run:{id}:running` key) and relays cancel signals back.

**Sweeper.** A background job in core-server (`server/core_server/background.py`, every
120 s under a Redis lock) re-files tickets for pending runs and **re-queues abandoned
runs**: a run that is `running` with no fresh heartbeat (worker OOM/SIGKILL) goes back to
`pending`. Durability therefore comes from Postgres alone — flushing Redis only delays
pending runs until the next sweep.

Retries and limits: `run.attempts` counts claims and `run.drains` counts graceful
hand-backs (`Runs.Requeue` at shutdown); the worker gives up after `BG_JOB_MAX_RETRIES`
(default 3) attempts or `BG_JOB_MAX_DRAINS` (default 50) drains. Per-run wall clock:
`BG_JOB_TIMEOUT_SECS` (default 24 h). Graceful drain on SIGTERM:
`BG_JOB_SHUTDOWN_GRACE_PERIOD_SECS` (default 180).

Cancellation records intent on the row (`run.cancel_action` / `cancel_reason`) and signals
the worker over the control channel; a run whose cancellation was requested ends
`interrupted` even if it raced to completion. Pending runs are settled directly. If the
worker is gone before it can report (drained at shutdown, or dead), the core settles the
run as cancelled instead of running it again (`settle_cancelled` in `servers/runs.py`).

A graceful shutdown hands running runs back to the queue at their next step, and the next
worker resumes them from the last checkpoint (`FF_RESUME_DRAINED_RUNS`, on by default).

Deleting a run or a thread also stops the worker executing it: the core signals a rollback
with the reason `run deleted`, and the run row goes when the worker reports back. Runs with
`DeltaChannel` state keep their checkpoints when deleted, because later runs on the thread
are rebuilt from them (§3).

**Double texting and steering.** All four `multitask_strategy` values work; the chat UI uses
the default, `enqueue`, so a message sent during a run waits as a pending run. "Send now" in
the UI marks that run in the KV store, and `SteeringMiddleware` (`agents/steering.py`) on the
main agent takes marked runs before its next model call: it cancels each with
`reason=taken` and adds its messages to the active run. The core accepts that reason only for
a run that is still pending (otherwise `NOT_FOUND`), so a message can never both join a run
and start its own. A run that is not taken in time starts by itself, as usual.

**Background subagents (pilot).** With `CAREER_AGENT_BACKGROUND_RESEARCH=true`,
`hiring-recon` is a graph of its own (`hiring_recon`, `agents/career_agent/background.py`)
that the main agent starts with deepagents' `start_async_task`. That creates a thread and a
run through an in-process SDK client, so the subagent's work is an ordinary run: owned by the
same user, queued, streamed and stopped like any other. When it ends, deepagents tells the
main agent: a busy one before its next model call, an idle one through a new run with
`multitask_strategy="reject"`. Three things here make that work:

- `server/api/sdk_loopback.py` registers the module names that
  `langgraph_sdk.get_client()` looks for. Without it, a client made during a run has no app
  to call. Its transport also marks the requests it makes, and `is_in_process_call()` reads
  that mark. Run context can't tell the two apart, because the server gives every request one.
- Runs an agent starts are marked `started_by_agent` in their metadata by `agents/auth.py`,
  which drops the key from outside requests. They don't use up run quotas or count as a
  parallel chat, but the spend limits apply.
- Deleting a thread also deletes the threads whose `parent_thread_id` metadata names it, among
  those the caller may delete, and stops their runs (`Threads.Delete`).

Thread status is **derived**, never set directly: `busy` while the thread has a pending or
running run, else `error` / `interrupted` / `idle` from `thread.failed` and
`thread.has_next`, which each finished run records (`Threads.SetJointStatus`). A run that
strict resume refused (`run.refused_resume`: the answer did not fit the interrupt) ends in
`error`, but its thread stays `interrupted`, still waiting for an answer.

**Status events.** Every change of a run's status is announced on its thread's stream as
`run_status {"run_id", "status"}`, and `deleted` when the row goes
(`server/core_server/runstatus.py`). `run.status_generation` counts the changes in the same
`UPDATE`, and doubles as the publish sequence number, so a late event is dropped rather than
showing a run going backwards. Any new statement that writes `run.status` must do the same;
`tests/server/test_run_status_events.py` checks it.

## 5. Streaming

The process that produces tokens (a worker that claimed the run) is not necessarily the
process holding the client's connection — so events rendezvous through Redis, fronted by
core-server:

worker → gRPC `Runs.Publish` → core-server → Redis → core-server (subscriber stream) →
backend → SSE/WebSocket to the browser.

Every published event is written by **one Lua script** (`server/core_server/streamer.py`),
so the copies below are atomic and share one stream id:

| Copy | Key | Holds | Lifetime |
|---|---|---|---|
| Live | `PUBLISH thread:{t}:run:{r}:stream` | every event | none (only if someone is subscribed) |
| Replay cache | Stream `thread:{t}:cache` | every event, message chunks included | `RESUMABLE_STREAM_TTL_SECONDS` (default 120 s) |
| Structural log | Stream `thread:{t}:events:v2` | everything **except** chunked message streams | ~8192 entries, 7 days |

A reader subscribes first and replays second, then drops live events whose id is already
covered — exactly-once across the seam by monotonic id comparison. The id doubles as the
wire `event_id` / `Last-Event-ID`, and publishes are idempotent per publisher sequence
number, so a retried publish is not stored twice.

`Runs.Stream` (one run) replays from the cache. `Threads.Stream` (a whole thread — what
the UI holds open) replays the **structural log merged with the cache**, log first: a
reader resumes live delivery after the newest replayed id, so anything published during
replay must be in the last read, and only the cache holds every event.

Why two replay stores: the cache is enough to resume a dropped connection, but the SDK
**rotates** its shared SSE whenever a subagent pane mounts mid-run, and a thread reopened
later rebuilds subagent activity from replayed `tools` / `values` / `lifecycle` events —
both long after 120 s. Keeping *everything* that long does not work: measured on a real
multi-subagent run, chunked message events (`messages`, `messages/partial|<ns>`) were ~99%
of entries and 95% of 66 MB, flooding a capped log until the earliest subagents' tool
events were trimmed. So the long-lived log is structural-only (a two-subagent run is ~85
entries / ~65 KB); message prose hydrates from thread state. Beyond its bounds, history
panes degrade to the input/output summary held in thread state.

Deleting a thread deletes its structural log at once. If a run is still executing, a
`run:{r}:deleted` marker stops that run from writing to the log again, so a deleted
conversation never lingers for a week; only the 120 s cache stays, for readers of the end.

The frontend (`@langchain/react` `useStream`) uses **run streams**:
`POST /threads/{thread_id}/runs/stream` starts and streams a run,
`GET /threads/{thread_id}/runs/{run_id}/stream` rejoins one, and
`GET /threads/{thread_id}/stream?stream_mode=lifecycle` follows the thread — run start and
end, interrupts, and `run_status`.

The older v2 event-streaming protocol (`POST|WebSocket /threads/{thread_id}/stream/events` +
`POST /threads/{thread_id}/commands`, in `server/api/api/event_streaming.py` behind
`FF_V2_EVENT_STREAMING`) still works but is **deprecated**: its responses carry a
`Deprecation` header and the server logs a warning when a client calls it. Nothing in this
repo does. Its wire format is `langchain-protocol` (pre-1.0, shared with the frontend SDK's
bundled copy — keep the two in lockstep; the backend may lead only by additive, optional
fields, as 0.0.22 does over the SDK's 0.0.21).

Cancellation travels a `:control` channel next to each run's stream, backed by a 300 s
`SET` so a worker that enters late still sees the signal.

Meta endpoints: `/ok` (LB health: `{"ok": true, "services": {"core_api": "healthy"}}` —
it pings core-server), `/info` (version + flags), `/metrics` (Prometheus), `/docs` +
`/openapi.json`, plus `/mcp` and `/a2a/{assistant_id}`.

## 6. Schema & migrations

13 tables; the important ones: `assistant`(+`assistant_versions`), `thread` (latest
materialized `values` for fast reads, plus the `has_next` / `failed` inputs of its derived
status), `run` (status, priority, `attempts` / `drains`, cancel state), `run_heartbeat`,
`checkpoints` / `checkpoint_blobs` / `checkpoint_writes` (state snapshots with
`parent_checkpoint_id` lineage → time travel), `store` (cross-thread KV — DeepAgents
memory), `cron`, `thread_ttl`, `checkpoint_delete_queue`, `schema_migrations`.

**Migrations are owned by this repo** (`backend/storage/migrations/`) and applied by
**core-server at boot** under a Redis lock (`server/core_server/migrations.py`, enabled by
`DB_MIGRATION_BY_CORE_API`): `CREATE TABLE IF NOT EXISTS schema_migrations`, skip every
`version <= MAX(version)`, apply the rest statement by statement in autocommit mode (so
`CREATE INDEX CONCURRENTLY` works), one `schema_migrations` row per file. A database already
at the shipped max is a clean no-op, so restarts and rolling deploys are safe. The backend
never migrates; it assumes the schema.

- `000001_init.up.sql` — the consolidated baseline: extensions, the original 11 tables,
  every index/constraint.
- `000002_run_lifecycle_and_priority.up.sql` — run cancel/priority/attempt columns, the
  `run_heartbeat` table, `thread.has_next` / `failed` / priority settings,
  `checkpoint_writes.task_path`, exact store TTLs. Purely additive and idempotent.
- `000003_run_status_events.up.sql` — `run.status_generation` and `run.refused_resume` (§4).

Add future changes as new files numbered `000004+` — **contiguous** numbers, since the
runner keys on `MAX(version)` — and keep them additive and idempotent (`IF NOT EXISTS`);
`tests/server/test_migrations_layout.py` enforces both. Never edit a file after it has been
applied anywhere. `backend/init.sql` only enables the pgvector extension on first volume
creation (the baseline also creates it defensively).

Most foreign keys are deliberately absent (write-path lock avoidance, independent GC);
referential integrity is app-enforced by core-server.

## 7. Configuration knobs

All read in `server/api/config/__init__.py` unless noted. The compose file sets the starred ones.

| Env var | Default | Meaning |
|---|---|---|
| `LANGGRAPH_RUNTIME_EDITION` ★ | — (**required**; router raises) | `postgres` selects the gRPC-backed runtime (`server/runtime/__init__.py`) |
| `PREFER_GRPC_CHECKPOINTER` ★ | `true` | checkpoints + store through core-server; the only supported value (§3) |
| `DB_MIGRATION_BY_CORE_API` ★ | `true` | core-server applies migrations and the backend needs no `REDIS_URI`; the only supported value. Set on both services |
| `POSTGRES_URI` ★ | — | **not used by the agent server** on the backend; it is the DSN for the usage ledger (`agents/usage.py`). Plain `postgresql://` |
| `LSD_GRPC_SERVER_ADDRESS` ★ | `localhost:50051` | where the backend dials core-server (compose: `core-server:50052`) |
| `LANGSERVE_GRAPHS` ★ | — | JSON `{graph_id: "path.py:variable"}`; any source containing `/` is loaded as a file path (`server/api/graph.py`) |
| `LANGGRAPH_HTTP` ★ | — | JSON `{"app": "path.py:app"}` — mounts a user Starlette/FastAPI app into the server (`load_custom_app`). Used for the artifact **files API** (`backend/agents/files_api.py`); add `"enable_custom_route_auth": true` (compose does) to put its routes behind the server's auth middleware in multi-user mode |
| `OBJECT_STORE_*` ★ | — | S3-compatible artifact storage: endpoint/bucket/region/creds/path-style. Local = SeaweedFS; cloud = S3 / GCS / Azure. Deliberately separate from `AWS_*` (Bedrock creds) |
| `SANDBOX_PROVIDER` (+ `SANDBOX_E2B_API_URL` / `SANDBOX_E2B_API_KEY` / `SANDBOX_TEMPLATE` / `SANDBOX_TTL_SECONDS` / `SANDBOX_EXECUTE_TIMEOUT` / `SANDBOX_CWD` / `SANDBOX_MAX_OUTPUT_BYTES`) | `none` | Whether the agents get an `execute` shell tool and where it runs: `none` = no shell (filesystem-only default backend; rendercv runs as a fixed host subprocess inside `render_resume_pdf`), `local` = host subprocess, `e2b` = remote microVM over the E2B API (self-hosted CubeSandbox / E2B Cloud — §10). Read by the *agent* package at graph build (`agents/career_agent/sandbox_backend.py`), not server config |
| `CLICKHOUSE_HOST` / `CLICKHOUSE_PORT` | `clickhouse` / `8123` | Warehouse the **analytics agent** reads. Compose overrides these for the backend service — `.env` carries only host-published ports, which don't resolve in-network |
| `CLICKHOUSE_AGENT_USER` / `CLICKHOUSE_AGENT_PASSWORD` | `analytics_agent` / — | The agent's dedicated read-only warehouse identity (SELECT on marts + staging, `readonly=2`, capped by settings constraints). Provisioned in `analytics/clickhouse/users.d/analytics-agent.xml`; compose must always pass the password to the `clickhouse` service, since an undefined `from_env` fails its whole config load |
| `CUBE_API_URL` / `DBT_DOCS_URL` | `http://cube:4000` / `http://dbt-docs:8080` | Metric definitions and the dbt manifest/catalog the analytics agent merges into its data dictionary. Read-only HTTP, unauthenticated in dev |
| `ANALYTICS_AGENT_ALLOWED_USERS` | — | Comma-separated user ids/emails allowed to run the analytics agent when auth is on; empty denies everyone. Ignored single-user. Read by the *agent* package (`agents/analytics_agent/access.py`), not server config |
| `N_JOBS_PER_WORKER` | `10` | embedded worker concurrency; `0` = web-only, no queue |
| `FF_CRONS_ENABLED` | `true` | cron scheduler in this process (keep exactly one) |
| `FF_V2_EVENT_STREAMING` | `true` | the deprecated v2 `/stream/events` + `/commands` routes (§5) |
| `FF_RESUME_DRAINED_RUNS` | `true` | runs interrupted by a graceful shutdown resume on the next worker; `false` ends them as errors |
| `FF_TRANSCRIPT_API` | `false` | `GET /threads/{id}/transcript` and the `transcript` thread stream mode. Not used here |
| `CORS_ALLOW_ORIGINS` | `*` | fine for local dev; **pin to the frontend origin** for any shared deployment |
| `LANGGRAPH_AUTH_TYPE` | `noop` | `noop` = unauthenticated single-user; custom auth backends live in `server/api/auth/`. See §8 |
| `LANGGRAPH_AUTH` | — | JSON `{"path": "…/agents/auth.py:auth", "disable_studio_auth": true}` — activates custom JWT auth + per-user authorization (§8). Unset = single-user |
| `REQUIRE_AUTH` | `false` | boot guard: `true` + no `LANGGRAPH_AUTH` → the server refuses to start (cloud safety net) |
| `AUTH_JWKS_URL` | — | JWKS endpoint the `@auth.authenticate` handler verifies bearer JWTs against (the frontend's `/api/auth/jwks`). Required when `LANGGRAPH_AUTH` is set |
| `AUTH_JWT_ISSUER` / `AUTH_JWT_AUDIENCE` | — | expected `iss` / `aud` claims (the frontend origin); checked when present |
| `BG_JOB_MAX_RETRIES` / `BG_JOB_MAX_DRAINS` / `BG_JOB_TIMEOUT_SECS` / `BG_JOB_SHUTDOWN_GRACE_PERIOD_SECS` | 3 / 50 / 86400 / 180 | run retry/drain/timeout budget |

core-server reads its own settings in `server/core_server/config.py`:

| Env var | Default | Meaning |
|---|---|---|
| `CORE_SERVER_BIND` ★ | `0.0.0.0:50052` | listen address |
| `CORE_SERVER_POSTGRES_URI` / `CORE_SERVER_REDIS_URI` ★ | fall back to `DATABASE_URI` / `POSTGRES_URI` and `REDIS_URI` | the only Postgres and Redis connections of the agent server |
| `MIGRATIONS_PATH` ★ | `backend/storage/migrations` | where the migration files live |
| `DB_MIGRATION_BY_CORE_API` ★ | `true` | apply migrations at boot |
| `ENABLE_ADMIN_APIS` ★ | `true` | `Admin.Truncate` wipes every table; compose sets `false` |
| `POSTGRES_POOL_MAX_SIZE` / `CORE_SERVER_POOL_MIN` | 50 / 2 | Postgres pool bounds |
| `RESUMABLE_STREAM_TTL_SECONDS` | 120 | replay-cache lifetime (§5) |
| `THREAD_EVENTS_MAXLEN` / `THREAD_EVENTS_TTL_SECONDS` | 8192 / 604800 | structural event log bounds (§5) |
| `BG_JOB_HEARTBEAT` | 120 | seconds without a heartbeat before the sweeper re-queues a running run |

## 8. Authentication & multi-user

The server ships the **complete LangGraph custom-auth framework** (`server/api/auth/`) but runs
it as **noop by default** — a single unauthenticated user, every resource shared. Setting
`LANGGRAPH_AUTH` flips the whole platform into per-user mode; unsetting it returns to exactly
the single-user behavior (every enforcement clause below collapses to empty). This dual mode is
a hard invariant: the local `docker compose up` experience must stay zero-login and byte-for-byte
unchanged.

**Enable it** (full steps in the README,
[Authentication & multi-user](../README.md#authentication--multi-user)): stand up the
frontend's [Better Auth](https://better-auth.com) (Google + email/password, JWT plugin), set
`LANGGRAPH_AUTH={"path": "…/agents/auth.py:auth", "disable_studio_auth": true}` plus
`AUTH_JWKS_URL` / `AUTH_JWT_ISSUER` / `AUTH_JWT_AUDIENCE`, add
`"enable_custom_route_auth": true` to `LANGGRAPH_HTTP`, pin `CORS_ALLOW_ORIGINS`, and in the
cloud set `REQUIRE_AUTH=true`.

### Request flow

```
browser ──session cookie──▶ frontend (Better Auth: mints short-lived EdDSA JWT, sub = user id)
   └──Authorization: Bearer <JWT>──▶ backend
        @auth.authenticate (agents/auth.py): verify JWT vs JWKS → identity
        AuthenticationMiddleware sets scope["user"]; ApiRoute enters the AuthContext ContextVar
        @auth.on.* handlers: stamp metadata.owner, return {"owner": id} filters, rewrite store ns
        merge_auth injects langgraph_auth_user into the run's configurable
        ops layer → gRPC → core-server servicers: translate filters → SQL WHERE (enforcement)
        worker restores langgraph_auth_user for the run → agent backends scope storage by identity
```

### Two halves: identity + authorization

1. **Authentication & authorization handlers** live in the *product* tree,
   `backend/agents/auth.py` (`auth = Auth()`), not in `server/`:
   - `@auth.authenticate` reads the `Authorization` bearer (works on HTTP **and** WebSocket
     scopes because it takes `authorization`, not `request`), verifies it against the JWKS with
     the algorithm **pinned to EdDSA** (never trusting the token header) and `iss`/`aud` checked,
     and returns the identity (`sub`).
   - `@auth.on.threads` / `.crons` stamp `metadata.owner = identity` on writes and return an
     `{"owner": identity}` filter; `@auth.on.assistants` allows reads for all and denies writes
     (assistants are shared system config); `@auth.on.store` rewrites each namespace so its first
     segment is the identity; a global default-deny `@auth.on` fails closed.

2. **Enforcement** happens in core-server. The ops layer *computes* auth filters and ships
   them on request protos; `auth_filter_sql` (`server/core_server/convert.py`) translates the
   `AuthFilter` protos (`$eq` / `$contains` / `$and` / `$or`) into **parameterized** JSONB
   predicates — keys and values always bound, never interpolated; values arrive as JSON
   text and are decoded before binding; the `owner` equality hits the
   `thread_owner_updated_idx` partial index. It is wired into every read/write of
   `threads` / `runs` / `crons` / `assistants`. Ownership is invisible-not-forbidden:
   a resource the caller doesn't own returns **`NOT_FOUND`**, never a 403 existence oracle.
   The API relies on the core for several of these checks, so the non-obvious sites carry
   the highest blast radius (each is pinned by `tests/server/test_core_ownership_gates.py`):
   - **`Threads.Stream`** gates ownership *before* subscribing — without it any
     authenticated caller could stream another user's live, token-by-token events by
     thread id. The v1 `/threads/{id}/stream` route has no check of its own.
   - **`Runs.Stream`** applies the join's filters before delivering anything; the API skips
     its own read check when resuming with `Last-Event-ID`.
   - **`Threads.Storage`** and **`Threads.Create`** (`if_exists=do_nothing` on someone
     else's thread id is a conflict, never silent adoption of its contents).
   - **`Runs.Create`** enforces `thread_filters` / `assistant_filters`, blocking a run
     injected into a thread the caller doesn't own.

### Per-user storage scoping

The two persistence tiers scope at **call time** (the agent backends are import-time singletons,
so identity comes from the run config, not construction), via
`backend/agents/career_agent/scope.py`:

- **KV store** (Postgres, DeepAgents `StoreBackend`): namespaces become
  `(<identity>, "career_agent", <area>)` when authenticated, and stay the original
  `("career_agent", <area>)` 2-tuple otherwise — no user segment appears in single-user mode, so
  pre-existing rows are untouched. Per-user memory (`/memory/preferences.md`) falls out for free.
- **Object store**: keys become `users/<identity>/career_agent/<area>/…` (or
  `users/default/…` single-user, matching the historical layout). The agent backend resolves
  identity from the run runtime; the files API from `request.user.identity`.

The frontend needs no per-user store logic: it keeps sending logical `["career_agent", …]`
namespaces and the `@auth.on.store` rewrite prepends identity transparently, landing on the same
rows the agent writes.

### What stays outside the wall

- **Meta/health/docs routes** (`/`, `/info`, `/ok`, `/metrics`, `/docs`, `/openapi.json`) are
  unauthenticated by design — `/metrics` leaks thread/run counts, so block it at the ingress in a
  shared deployment.
- **MCP (`/mcp`) and A2A (`/a2a`)** are authentication-gated but have **no per-resource
  authorization** of their own yet — disable them (`disable_mcp` / `disable_a2a` in
  `LANGGRAPH_HTTP`) until that is audited.
- **Studio backdoors** are closed by `disable_studio_auth: true`; also never set
  `LANGSMITH_LANGGRAPH_API_VARIANT=local_dev` in production.
- Browsers can't set an `Authorization` header on a raw WebSocket handshake, so the frontend
  streams over the **SSE POST** transport (which carries the bearer); the WS route stays for
  non-browser clients.

## 9. Known limitations

Real properties of this codebase, listed so nobody is surprised later:

1. **Event replay is bounded, not archival.** The structural event log (§5) makes
   reconnects, SDK stream rotations, and history views lossless within its bounds
   (~8192 structural entries, 7-day TTL); chunked message streams replay for 120 s only.
   Beyond that, replay degrades gracefully: final state always rehydrates from Postgres,
   but per-tool subagent activity older than the log is gone. Truly durable pane history
   would have to be derived from the namespaced checkpoints.
2. **core-server implements the subset of the data plane this deployment uses.** Not
   implemented: store vector search / indexing (`Store.Batch` covers get/put/search by
   prefix/list namespaces) and the multi-process `Orchestrator` dispatch, which fail at the
   first call. **At-rest encryption (`LANGGRAPH_AES_KEY`, custom encryption callbacks) is
   missing too, but silently:** the core ignores the encryption context, so data is stored
   in plaintext even with a key set.
3. **Pruning a thread with delta channels frees less than it could.** `keep_latest` (thread
   TTL or `/threads/prune`) keeps every ancestor checkpoint that wrote to a `DeltaChannel`
   (§3), including those older than its last snapshot. State is never lost. No TTL is
   configured here.
4. **Referential integrity is app-enforced** (FKs absent by design); a data-plane bug can
   orphan rows silently.
5. **Only the `postgres` runtime edition is supported.** The in-memory edition needs a
   separate core binary that this repo does not ship.
6. **The opt-in shell is host-local in `local` mode.** The default `SANDBOX_PROVIDER=none` gives
   the agents no `execute` tool at all. Multi-user mode (§8) isolates *data*, but with
   `SANDBOX_PROVIDER=local` `VirtualPathShellBackend` runs `execute` commands via `subprocess`
   on the host — fine for a single user or a trusted team. To offer a shell with public signup
   open, use `SANDBOX_PROVIDER=e2b` so every command runs in an isolated remote microVM (§10,
   `deploy/cubesandbox/`); the HiL approval gate applies in both shell modes.
7. **MCP / A2A carry no per-resource authorization** (§8) — only authentication. Disable them in
   a shared deployment until per-user scoping is wired into those handlers.

8. **Background research is a pilot** (§4). Its end can go unannounced until the next message
   in three cases: it ends in the instant the main agent's own turn ends, the main agent's last
   run was stopped while the subagent kept going, or a spend limit refuses the run that would
   announce it. The report is saved either way, and the main agent hears of it at its next run.
   It holds a worker slot (`N_JOBS_PER_WORKER`) while it works, the UI's step limit doesn't
   reach it, it never gets the shell tool, and `deploy/` doesn't register its graph.

## 10. Production sketch

Locally, one `backend` container fuses web + workers + cron. To scale (same image, different
commands/env):

- **api-web** — uvicorn, `N_JOBS_PER_WORKER=0`, `FF_CRONS_ENABLED=false`; scale on
  connections/CPU.
- **api-worker** — `python -m server.api.queue_entrypoint`, `N_JOBS_PER_WORKER=K`;
  scale on pending-run backlog (runs are LLM-I/O-bound — push K up before adding pods).
- **cron** — one replica.
- **core-server** — 2–3 replicas behind a headless service with client-side gRPC LB; its
  ceiling is Postgres connections, not RPS. It is the only Postgres client of the agent
  server, so the budget is simply `core_replicas × POSTGRES_POOL_MAX_SIZE` (default 50)
  plus the frontend's auth pool — size it against Postgres `max_connections`. Migrations
  and the sweepers take Redis locks, so several replicas are safe.
- Set worker `terminationGracePeriodSeconds ≥ BG_JOB_SHUTDOWN_GRACE_PERIOD_SECS`.

Serverless containers (Cloud Run / Fargate / Container Apps) fit this workload with no code
changes; FaaS does not (long runs, persistent gRPC, SSE). Binary artifacts already live behind
an S3-compatible client (`OBJECT_STORE_*`), so in the cloud the SeaweedFS service is replaced
by a managed bucket (S3 / GCS / Azure) — provision versioning/SSE/IAM there; no app changes.
In the default `none` and in `local` mode renders use a throwaway `TemporaryDirectory` (worker
pods need only ordinary ephemeral `/tmp`); in `e2b` mode the render scratch lives inside the
sandbox.

**Sandboxed shell execution (opt-in).** The default `none` needs nothing here. If a deployment
serving untrusted users opts into the agents' shell, run it off-host: `SANDBOX_PROVIDER=e2b` swaps the composite default for an E2B-protocol backend
(`agents/career_agent/sandbox_backend.py`) that gives each conversation a **thread-scoped
microVM** — rediscovered by sandbox metadata across worker restarts, idle-reaped after
`SANDBOX_TTL_SECONDS`, and created with an empty environment so no provider secrets ever enter
it. The endpoint is a self-hosted [CubeSandbox](https://github.com/TencentCloud/CubeSandbox)
deployment — a dedicated Linux host (custom PVM kernel on x86_64 cloud VMs, or native-KVM bare
metal incl. ARM64, XFS at `/data/cubelet`), deliberately **not** a compose service — reached
over HTTP `:3000` by every api-web / api-worker replica. Provisioning, the NextRole template
image (python 3.13 + `rendercv[full]`), auth, and network hardening:
[`deploy/cubesandbox/README.md`](../deploy/cubesandbox/README.md). The same code path targets
E2B Cloud by leaving `SANDBOX_E2B_API_URL` empty. HiL execute approval stays on in both modes.

For a multi-tenant deployment, additionally enable auth (§8) on **every** replica that serves
the API (`LANGGRAPH_AUTH` + `REQUIRE_AUTH=true` so a misconfigured pod refuses to boot rather
than serving everyone's data), pin `CORS_ALLOW_ORIGINS`, make the frontend's JWKS endpoint
reachable from the backend pods, terminate TLS at the ingress, and block the unauthenticated
meta routes (`/metrics`, `/docs`). The auth identity travels in the run's `configurable` and is
restored by the worker, so storage scoping (§8) holds on `api-worker` pods exactly as on
`api-web`.

## 11. Maintenance: generated code, pins & tests

- **Generated code:** `server/grpc_common/proto/` is protoc/grpcio-tools output — never hand-edit,
  lint, or format it. It is excluded three ways: `[tool.ruff] exclude` (top-level — a
  `[tool.ruff.lint]` exclude would silently not cover `ruff format`), the pre-commit ruff
  hooks' `exclude:` regex (pre-commit passes filenames explicitly, which bypasses ruff's own
  exclude), and `.gitattributes` `linguist-generated`. Regenerate only with
  `grpcio-tools==1.81.1` (dev group) — it must equal the `GRPC_GENERATED_VERSION` baked
  into the stubs, and the runtime `grpcio>=1.85,<1.86` must be at least that. The stubs import `google.protobuf`
  well-known types purely for their descriptor-pool registration side effects; stripping
  "unused" imports there breaks every server import. The generator emits four files per
  proto module and two kinds are deleted after every regeneration because nothing uses them:
  every `*_pb2_grpc.pyi`, and the `*_pb2_grpc.py` of the `enum_*` modules (no service, not
  imported by the package `__init__`). The `*_pb2.pyi` stubs stay — message classes are
  built dynamically, so the type checker needs them for `tests/server/`.
  `tests/server/test_server_adaptations.py` fails if the unused files come back.
- **Dependency ceilings are compat pins, not staleness:** `grpcio<1.86` and
  `grpcio-health-checking<1.82` (stubs), `protobuf<7`, `sse-starlette<3.4`,
  `jsonschema-rs<0.45`, `structlog<26`, `langgraph<2`, `mcp<3` (the `/mcp` endpoint's SDK;
  the band is repeated in `server/api/api/mcp/_sdk.py` and a test keeps the two equal),
  `langchain-protocol<0.1` (wire format shared with the frontend SDK — bump both sides
  together).
- **`langgraph-checkpoint-postgres>=3.3.0` is a contract floor, not staleness:**
  `core_server/checkpoint.py` drives that package's private stage-1 walk helpers
  (`_ingest_stage1_page` / `_try_advance_walks`) for delta-channel history (§3) and mirrors
  their SQL column contract (`ver_i`/`hb_i`/`inline_i`). Both changed shape in 3.1.2 and
  500'd every state read while the unit suite stayed green;
  `tests/server/test_delta_history_core.py` trips when they drift again. After bumping this
  package, also load a real thread's state on the running stack.
- **Upgrading the server packages** replaces `api`, `runtime`, `grpc_common` wholesale and
  renames **import paths only** (wire/data names such as the `langgraph_api_version` run
  metadata key stay). A handful of deliberate local differences are then re-applied; each
  is pinned by `tests/server/test_server_adaptations.py` so a missed one fails at
  `uv run pytest`: the `server.runtime_<edition>` router, the `REQUIRE_AUTH` boot guard,
  the OpenAPI ordering for a mounted custom app, no license machinery, no usage telemetry,
  the in-place `/mcp` SDK requirement, the module names `run_error_category.py` matches in
  tracebacks, the in-process SDK client (`sdk_loopback.py` and its call in
  `api/__init__.py`), and `uuid7`'s timestamp argument (`tests/server/test_uuids.py`). `core_server` and `runtime_postgres` are
  repo-owned and are not replaced.
- **Quality gates:** the server packages run under a scoped `per-file-ignores` entry in
  `backend/pyproject.toml` (noisy stylistic families off; `F`/`E`/`W`/`B`/`I`/`DTZ`/`RUF`
  stay on and are clean) and are excluded from `ty` (`[tool.ty.src]`). `agents/` and
  `tests/` keep the full strict bar. **One-time `S` (security) review:** 46 findings, all
  by-design — S608 SQL built from trusted internal templates (the data plane owns its
  schema), S104 servers binding 0.0.0.0 inside containers, S311 `random` for retry jitter,
  S110/S112 best-effort cleanup paths. Nothing user-input-reachable.
- **Tests:** `server/api` carries no mirrored unit tests (see `backend/AGENTS.md`) — its
  correctness bar is the e2e contract: `backend/tests/server/test_smoke.py`
  (integration-marked) plus the frontend round-trip. The repo-owned data plane is
  unit-tested where a regression would be silent or security-relevant
  (`backend/tests/server/`): auth-filter SQL, ownership gates, delta-channel history,
  decoding of checkpoint rows written before the core owned them, the event-log retention
  rules, run status events, queue scoring, and the migration layout.
  `test_core_data_plane.py` (integration-marked) runs the handlers against the local Postgres
  and Redis for what only SQL and Lua can show. Importing `server.api.*` needs
  `LANGGRAPH_RUNTIME_EDITION` set; the `run_server_python` fixture runs such checks in a
  fresh interpreter because the server reads its configuration at import time.
