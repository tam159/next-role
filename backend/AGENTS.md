# backend/AGENTS.md

Python 3.14 backend. Built on LangChain / LangGraph / DeepAgents for the career-agent workflow.

## Tooling

- **Package manager**: `uv` only. Use `uv add <pkg>` / `uv add --dev <pkg>`; never `pip install`.
- **Run a script**: `uv run <cmd>` (e.g., `uv run python -m app`, `uv run pytest`).
- **Lint**: `uv run ruff check --fix` (or let pre-commit do it).
- **Format**: `uv run ruff format`.
- **Type check**: `uv run ty check` — this is `astral-sh/ty`, not `mypy` or `pyright`. Pre-commit gates on it.
- **Tests**: see [Testing](#testing) below.

## Style

- **Line length: 100** (ruff). Matches the frontend; keep them in sync.
- **Ruff config selects `ALL`** with targeted ignores in `pyproject.toml`. Read the ignore list before assuming a rule is off — most are on. Notably enforced: docstrings (`D`), security (`S`), complexity (`C901`, max 10), naming (`N`), type-annotations (`ANN`).
- Underscore-prefixed names are allowed unused (`dummy-variable-rgx`).
- Per-file: `__init__.py` allows `F401` (re-exports); notebooks allow `D100`.

### Last-resort suppressions

`ruff` (with `select = ["ALL"]`) and `ty` are strict — sometimes a rule is wrong for the situation. Try a real fix first. If it still won't pass after a couple of honest attempts, suppress narrowly on the offending line:

- **Ruff**: `# noqa: <CODE>` with the specific code from the error (e.g., `# noqa: SLF001` for private-member access). Never bare `# noqa`.
- **Ty (type check)**: `# type: ignore # noqa: PGH003` — the `# noqa: PGH003` keeps ruff from complaining about the blanket type-ignore.

Suppress one line at a time. Don't blanket-disable a rule in `pyproject.toml` to make a single error go away.

## Server packages

Everything under `server/` (`api`, `runtime`, `runtime_postgres`, `grpc_common`, `core_server`) is the **agent server** — the platform that serves the LangGraph Server API and runs the agents. Design, topology, and maintenance notes live in [`ARCHITECTURE.md`](ARCHITECTURE.md). House rules:

- **Infrastructure, not product**: fix bugs surgically; don't refactor casually — this code is stable plumbing that the whole product sits on, and churn here has outsized blast radius.
- **Relaxed quality gates by design**: a scoped `per-file-ignores` block in `pyproject.toml` turns off the noisy stylistic rule families for these dirs; ty excludes them (`[tool.ty.src]`). `agents/` and `tests/` keep the full strict bar — don't let server-package leniency leak there.
- **`server/grpc_common/proto/` is generated** — never hand-edit, lint, or format it (excluded in the top-level `[tool.ruff] exclude` AND the pre-commit hooks' `exclude:` — both are required; see `ARCHITECTURE.md` §11). Regenerate only with `grpcio-tools==1.81.1`, then delete the unused outputs again (every `*_pb2_grpc.pyi`, and the service-less `enum_*_pb2_grpc.py`); a test in `tests/server/test_server_adaptations.py` fails if they come back.
- **core-server owns all persistence**: migrations, checkpoints, the KV store, the run queue and the event streams all live in `server/core_server/`; the API process opens no database or Redis connection (`PREFER_GRPC_CHECKPOINTER=true`, `DB_MIGRATION_BY_CORE_API=true` — the only supported values). `server/runtime_postgres/` is five re-export modules, not a place for SQL.
- **Two ownership classes**: `api`, `runtime` and `grpc_common` are replaced wholesale on a server upgrade (import paths renamed, nothing else) and then a short list of local differences is re-applied — `tests/server/test_server_adaptations.py` pins each one, so add a test there when you introduce another. `core_server` and `runtime_postgres` are repo-owned: changes there are ordinary code changes.
- **Import gotcha**: `server.api.*` reads its configuration at import time and needs `LANGGRAPH_RUNTIME_EDITION` set; tests that depend on env vars run in a fresh interpreter via the `run_server_python` fixture (`tests/server/conftest.py`). `server.core_server.*` imports without any env.
- **Tests**: `server/api` has no mirrored unit tests — its bar is the e2e contract (`tests/server/test_smoke.py` integration tests + the frontend round-trip). The data plane is unit-tested where a regression would be silent or security-relevant (`tests/server/`): auth-filter SQL, ownership gates, delta-channel history, old checkpoint rows, event-log retention, run status events, queue scoring, migration layout. `test_core_data_plane.py` (integration) runs the handlers against the local Postgres and Redis. Extend those when you change the matching code.

## Testing

> **Current phase: unit tests + integration tests against the local DB.** LLM evals are deferred (slow + costly). When you create or modify code, write or update **unit tests** by default, and add **integration tests** when the code's value lives in real DB/Redis/HTTP behavior (e.g., pgvector queries, transaction semantics, connection pooling). Do **not** create `@pytest.mark.eval` tests — that marker exists for future use only.

- **Layout**: `backend/tests/` mirrors `backend/agents/` (so `agents/analytics_agent/` has `tests/analytics_agent/`). A source file `agents/<pkg>/<module>.py` has its tests at `tests/<pkg>/test_<module>.py` (e.g., `agents/career_agent/tools.py` → `tests/career_agent/test_tools.py`). **No `__init__.py` needed** — pytest runs in `--import-mode=importlib`, so test subdirectories are plain folders.
- **One source module → can have multiple test files** when concerns are unrelated: split as `test_<module>_<concern>.py` (e.g., `test_tools_parsing.py`, `test_tools_search.py`). Don't pile everything into one giant test file.
- **Run** (from `backend/` — `testpaths = ["tests"]` is relative):
  - Default (fast unit tests only): `cd backend && uv run pytest`
  - Single file: `cd backend && uv run pytest tests/career_agent/test_tools.py`
  - Single test: append `::test_function_name` to the file path
  - Integration tests: `cd backend && uv run pytest -m integration` (assumes the local stack is up)
  - Unit + integration together: `cd backend && uv run pytest -m 'not eval'`
- **Unit tests** (the default, untagged):
  - Add or update the matching test at the mirrored path when you create or modify code.
  - Must be fast and deterministic. Mock external dependencies (`unittest.mock.patch`).
  - **Don't assert on raw LLM output** — it's non-deterministic. Mock the model client and assert on the surrounding logic: what gets passed in, how the response is parsed, error handling. Real LLM evaluation belongs in an eval suite (deferred).
  - Run at least the matching test file to confirm green before reporting work as done. Run the full default suite for cross-cutting changes.
- **Integration tests** (tagged `@pytest.mark.integration`):
  - Use for code whose behavior depends on the live DB/Redis/HTTP — pgvector queries, real transactions, multi-statement flows. Mocking these would lie.
  - Connect to the local stack via `POSTGRES_URI` / `REDIS_URI` from `.env`. Stack-up handling is in the root [Local development](../AGENTS.md#local-development) section.
  - Tests must clean up after themselves (use a transaction that rolls back, or delete inserted rows in a fixture teardown). Don't pollute the dev DB.
  - Skipped from the default run by `addopts = "... -m 'not integration and not eval'"` in `pyproject.toml`. Run them manually with `-m integration` when relevant; CI will run them later.
- **Async**: `asyncio_mode = "auto"` is set in `pyproject.toml`, so write `async def test_...` directly — no `@pytest.mark.asyncio` decorator needed.
- **Scoped fixtures**: a `conftest.py` in a subpackage (e.g., `tests/career_agent/conftest.py`) is only loaded for tests under it. Keep package-specific fixtures there instead of bloating `tests/conftest.py`. Don't create empty `conftest.py` upfront — wait until a fixture is shared.

### Deferred: LLM evals

`@pytest.mark.eval` is declared in `pyproject.toml` and excluded from the default run. It's for future LLM evaluation tests (slow, costly, non-deterministic). Until eval work begins, the marker should not appear in code.

## Local database

- **Postgres 18 + pgvector** via `docker compose up postgres`. Connection: `POSTGRES_URI` in `.env`; local port is `${POSTGRES_LOCAL_PORT}` (default `5449`). Driver is `psycopg` (psycopg3).
- **Schema is owned by `backend/storage/migrations/`** (versioned SQL), applied by **core-server** at container startup under a Redis lock — don't write or expect Alembic/SQLModel migrations of your own. New files take the next contiguous number and must be additive and idempotent (`IF NOT EXISTS`); `tests/server/test_migrations_layout.py` enforces both. `backend/init.sql` only enables the `vector` extension at first volume creation.
- **To understand the schema, query the live DB** via the `next-role-postgres` MCP (`@bytebase/dbhub`). Default schema is `public`. Prefer it over reading source: list tables → describe the ones relevant to the task. Don't shell into `psql`.

## Local object storage

- **SeaweedFS (S3-compatible)** via docker compose (`object-store` service, S3 API on `${OBJECT_STORE_LOCAL_PORT}`, filer UI on `${OBJECT_STORE_UI_LOCAL_PORT}`). Binary artifact prefixes (`/upload/`, `/tailored_resume/`, `/interview_battlecard/`) live here as objects under `users/<scope>/career_agent/<area>/<relpath>` — `<scope>` is the authenticated identity in multi-user mode and `default` single-user (see the Authentication section + `scope.py`). The mapping is `agents/career_agent/object_storage.py`, shared by the agent's `ObjectStoreBackend` routes and the files HTTP API (`agents/files_api.py`, mounted via `LANGGRAPH_HTTP`).
- **Config**: `OBJECT_STORE_*` in `.env` — never reuse `AWS_*` (those are live Bedrock creds). In the cloud, point `OBJECT_STORE_*` at S3 / GCS / Azure (`obstore` speaks all three).
- **Testing**: unit tests run against `obstore.store.MemoryStore` (no emulator needed); `@pytest.mark.integration` tests hit the compose SeaweedFS via the host-side endpoint from `.env`.
- rendercv renders in a throwaway scratch dir (see `render_resume_pdf` in `tools.py` + `render_scratch.py`): a host `TemporaryDirectory` under `SANDBOX_PROVIDER=none` (default, rendered as a PATH-only subprocess) or `local`, a dir inside the remote sandbox under `e2b`. The `.pdf` and `.typ` outputs are published to `/tailored_resume/` in the object store; no artifact ever lives in the repo tree.
- `vendor/typst_packages/` holds the Typst packages rendercv imports but doesn't bundle, byte-identical to `github.com/typst/packages`. The Dockerfile copies them into Typst's cache so renders never download anything. `test_vendored_typst_packages.py` fails when a rendercv bump needs another version: replace the directory, then rebuild the image.

## Authentication & per-user scoping (multi-user, opt-in)

Off by default (`LANGGRAPH_AUTH` unset → the vendored server's noop auth, single-user). When set, the server activates its custom-auth framework and enforces per-user isolation. See `.env.example` for the enable steps and the full three-PR history in `git log` (phases 1–4).

- **AuthN + authZ handlers**: `backend/agents/auth.py` (`auth = Auth()`). `@auth.authenticate` verifies the frontend's Better Auth bearer JWT against its JWKS — **EdDSA pinned** (never trust the token `alg`), `iss`/`aud` checked; uses the `authorization` param (not `request`, which breaks WebSocket scopes). `@auth.on.*` stamp `metadata.owner` + return `{"owner": id}` (threads/runs/crons), deny assistant writes, rewrite store namespaces to the identity, and a global default-deny fails closed.
- **Enforcement lives in core-server**: the ops layer ships auth filters on request protos and the core turns them into SQL. `auth_filter_sql` (`server/core_server/convert.py`) translates `AuthFilter` protos → **parameterized** JSONB predicates (keys and values always bound, never interpolated; values arrive as JSON text and are decoded first — binding the raw text matches nothing). It's wired into threads/runs/crons/assistants Get/Search/Count/Patch/Delete/Copy. When you touch a handler's query, keep the filter clause — unowned rows must stay `NOT_FOUND`. **Highest-risk sites** (the API relies on the core for these, with no check of its own on some routes): `Threads.Stream` and `Runs.Stream` (ownership check before anything is subscribed or delivered), `Threads.Storage`, `Threads.Create` (`if_exists=do_nothing` on someone else's id is a conflict, never adoption), and `Runs.Create` (`thread_filters`/`assistant_filters`).
- **Artifact areas are a registry** (`object_storage.AREA_ROOTS`): each area name maps to the agent whose key space it lives in, so `/upload/` lands under `users/<scope>/career_agent/` and the analytics agent's `/charts/` under `users/<scope>/analytics_agent/`. The same mapping is the files-API allowlist. Adding an area means one entry there plus the route in that agent's `agents.py`.
- **Per-user storage** (`backend/agents/career_agent/scope.py`): resolves identity at call time from the run config (`configurable.langgraph_auth_user`). `kv_namespace(area)` prepends the identity **only when present** (single-user keeps the original 2-tuple — no `default` segment); `object_scope(identity)` maps to `users/<id|default>/career_agent`. The object-key builders in `object_storage.py` take a `scope`; the agent backend auto-resolves it, the files API passes `request.user.identity`.
- **Dual-mode invariant**: with `LANGGRAPH_AUTH` unset, every filter clause collapses to a no-op (`(1=1)`, and the stream gates skip their lookup) and every namespace/key falls back to its single-user form — the SQL and storage layout must stay byte-for-byte the pre-auth behavior. Test both modes.
- **Boot guard**: `REQUIRE_AUTH=true` + no `LANGGRAPH_AUTH` raises at config import (cloud safety net).
- **Shared-deployment limits are opt-in env flags, off by default** — local clones keep every capability. `MODEL_OVERRIDE_ENABLED=false` makes `ModelOverrideMiddleware` ignore per-run model keys (the server-side lock; hiding the UI field is not enough). `QUOTA_*` (`agents/usage.py`) turns on usage quotas: a `UsageMeter` callback bound via `with_usage_metering` records every chat-model call (subagents and summarization included) into the self-created `usage_ledger` table, and the `threads.create_run` handler in `auth.py` refuses over-quota runs with `429`. Runs that an agent starts itself (background subagents and the notification when they end) are exempt from the run and concurrency limits but not from the spend limits; `auth.py` recognizes them with `server.api.sdk_loopback.is_in_process_call()`, never by anything the request carries. With every limit at `0` nothing touches the DB and the graphs are unchanged — keep it that way.
- **Tests**: the filter translation and the ownership gates are pure and injection-safety-critical → unit-tested in `tests/server/test_auth_filter_sql.py` and `tests/server/test_core_ownership_gates.py` (pytest `pythonpath = ["..", "."]` makes `server.*` importable). Scope + files-API-auth tests live under `tests/career_agent/test_scope.py` and `tests/test_files_api_auth.py`.

## Library docs

For tasks involving the **LangChain ecosystem** (LangChain, LangGraph, LangSmith) or the **LlamaIndex ecosystem** (LlamaIndex, LlamaCloud, LlamaParse, LlamaExtract, LlamaSplit, LlamaClassify), use the dedicated MCP servers in addition to Context7:

- `mcp__docs-langchain__*` — LangChain / LangGraph / LangSmith
- `mcp__llama-index-docs__*` — LlamaIndex family

## Gotchas

- LLM provider keys (OpenAI / Anthropic / Google / AWS / Tavily / TinyFish) come from `.env` via `pydantic-settings` and `python-dotenv`. Don't hardcode.
- `langchain` is on the v1 line (`>=1.2`); APIs differ from older v0.x snippets you may see online.
