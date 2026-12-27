# NextRole Backend

The backend has two halves: the **agents** (the product) and the **agent server** (the
platform that runs them). Both live in this directory and ship as one Docker image that the
compose file runs as two services — `backend` (HTTP/SSE/WebSocket API + in-process graph
workers) and `core-server` (the gRPC data plane that owns all persistence: migrations,
checkpoints, store, run queue, and event streams).

The server implements the LangGraph Server API, so any `@langchain/langgraph-sdk` client —
including the NextRole frontend — can talk to it, and the agents are also reachable over
[MCP](https://modelcontextprotocol.io) (`/mcp`) and A2A (`/a2a/{assistant_id}`) with no
extra code. See [`ARCHITECTURE.md`](ARCHITECTURE.md) for the full design.

## Folder structure

```
backend/
├── agents/                  # First-party agents and their shared HTTP/auth modules
│   ├── career_agent/        #   career workflow: graph, tools, prompts, skills
│   ├── analytics_agent/     #   warehouse analysis and persistent charts
│   ├── auth.py              #   optional multi-user authentication/authorization
│   ├── steering.py          #   queued messages join the run in progress
│   ├── subagent_timing.py   #   subagent durations, kept with the thread
│   ├── usage.py             #   usage ledger and quotas
│   └── files_api.py         #   allowlisted /files/* API over object storage
├── server/                  # The agent server platform
│   ├── api/                 #   ASGI app — routes, auth, streaming, graph
│   │                        #   loading, run workers, gRPC client
│   ├── runtime/             #   Edition router (selects the runtime backend)
│   ├── runtime_postgres/    #   Postgres edition: thin re-exports of the core-backed runtime
│   ├── grpc_common/         #   gRPC contract: generated proto stubs (never
│   │                        #   edit proto/ by hand!) + proto↔python conversion
│   ├── core_server/         #   gRPC data plane (python -m server.core_server): SQL,
│   │                        #   migrations, checkpoints, store, run queue, streams
│   ├── openapi.json         #   Served API spec — must sit next to api/
│   └── logging.json         #   Uvicorn log config
├── storage/migrations/      # Versioned schema (000001 baseline + follow-ups), applied by core-server
├── vendor/typst_packages/   # Typst packages rendercv needs, baked into the image
├── tests/                   # Agent/auth/files tests, data-plane unit tests, server smoke tests
├── ARCHITECTURE.md          # Agent-server topology and maintenance guide
├── init.sql                 # Enables pgvector when Postgres is first initialized
├── Dockerfile               # One image for both services (python:3.14-slim + uv)
├── pyproject.toml           # Single uv project: agent + server dependencies
└── uv.lock                  # Reproducible Python dependency lock
```

Everything under `server/` runs under deliberately relaxed lint/type gates; `agents/` and
`tests/` keep the repo's full strict bar. House rules for touching server code are in
[`AGENTS.md`](AGENTS.md).

## Running

The whole stack runs from the repo root:

```bash
docker compose up -d          # app, data, object-storage, and analytics services
```

- API: `http://localhost:${LANGGRAPH_LOCAL_PORT}` — health at `/ok`, docs at `/docs`
- Backend code hot-reloads (uvicorn `--reload` over the bind mount); `core-server` needs
  `docker compose restart core-server` after edits to `core_server/` or `grpc_common/`
- Database schema is applied automatically when `core-server` boots (`storage/migrations/`)

## Development

Tooling is `uv`-only (see [`AGENTS.md`](AGENTS.md) for the full conventions):

```bash
uv sync                      # install deps (from backend/)
uv run pytest                # unit tests (fast, default)
uv run pytest -m integration # server smoke tests — needs the stack up
uv run ruff check --fix && uv run ruff format
uv run ty check              # type check (astral-sh/ty)
```

Graphs are registered via the `LANGSERVE_GRAPHS` env in `docker-compose.yml` — a JSON map of
graph id → `path/to/module.py:variable`. Adding a new agent means a new package under
`agents/`, a compiled graph object, and one entry in that map.
