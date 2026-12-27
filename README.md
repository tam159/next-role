<div align="center">

<a href="https://github.com/tam159/next-role" target="_blank">
  <picture>
    <img alt="NextRole" src="docs/images/next-role-logo-transparent.png" width="180" height="180">
  </picture>
</a>

# NextRole 🚀

### ✨ GenAI-Accelerated Career Advancement ✨

**Upload your CV + a job description. Get a tailored resume PDF, a researched interview-prep doc, and a day-of battlecard cheat sheet — built by a multi-agent system with long-term memory.**

🌐 **Try it free at [app.next-role.dev](https://app.next-role.dev)** ([next-role.dev](https://next-role.dev)), or self-host it in minutes with the [Quick Start](#quick-start) below.

<!-- Row 1 · project -->

![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)
![Next.js](https://img.shields.io/badge/Next.js-16-000000?logo=nextdotjs&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
[![Website](https://img.shields.io/badge/website-next--role.dev-0e9f6e)](https://next-role.dev)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)
[![GitHub stars](https://img.shields.io/github/stars/tam159/next-role?style=social)](https://github.com/tam159/next-role/stargazers)

<!-- Row 2 · AI stack -->

![LangChain](https://img.shields.io/badge/LangChain-v1-1C3C3C?logo=langchain&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1.x-FF6F61)
![DeepAgents](https://img.shields.io/badge/DeepAgents-0.7-6E56CF)
![LangSmith](https://img.shields.io/badge/Observability-LangSmith-FF6F61)
![Exposes MCP + A2A](https://img.shields.io/badge/exposes-MCP%20%2B%20A2A-0A7EA4)

<br/>

<img alt="NextRole start page — chat-driven prep on the left, a live artifact workspace on the right" src="docs/images/next-role-hero-image.png" width="100%">

▶️ **[Meet the agents — NextRole in 72 seconds](#meet-the-agents--nextrole-in-72-seconds)**

</div>

---

## What is NextRole?

Preparing for an interview takes hours of tedious resume tailoring and company research. **NextRole automates the heavy lifting.** Hand it your current CV and a target Job Description (or just a JD URL) — whether you're applying externally or angling for an internal move — and a team of specialized AI agents researches the company, rewrites your resume to fit, coaches you round-by-round, and prints a cheat sheet for the day of.

- 📄 **Tailored resume → PDF** — your experience rewritten against the exact JD + company research, rendered with [`rendercv`](https://github.com/rendercv/rendercv) (editable & re-renderable).
- 🔍 **Deep company & role recon** — live web research distilled into a match analysis.
- 🎯 **Structured interview prep** — a self-introduction, one bank of STAR stories mapped to the role, and a short plan per round.
- ⚡ **Day-of battlecard** — a one-page-per-round PDF cheat sheet for the final high-pressure review.
- 🗓️ **Time-boxed prep plans** — a study plan that fits 1 month, 2 weeks, or just 3 hours.
- 🔗 **Paste a JD URL** — point it at a careers page; it extracts and processes the posting for you.
- 💬 **Iterate by chatting** — "add a 4th round", "add React to my skills" — streaming multi-turn edits, with the right agent owning each file.
- 🗂️ **Built-in workspace** — upload, preview (PDF / MD / YAML / JSON / code), print-to-PDF, and swap the LLM at runtime.

## Demo

### Meet the agents — NextRole in 72 seconds

<video src="https://github.com/user-attachments/assets/849052dd-430d-4af6-af21-f79309113599" width="100%" controls>
  Your browser does not support the video tag.
</video>

▶️ **[Watch it on YouTube »](https://youtu.be/EC4Q8WSXVII)**

### Career agent — from CV and JD to interview-ready

<video src="https://github.com/user-attachments/assets/103b13fb-931f-4258-a131-4f6329b14f8d" width="100%" controls>
  Your browser does not support the video tag.
</video>

▶️ **[Watch the full walkthrough in HD on YouTube »](https://youtu.be/EItEczXPu0Y)**

### Analytics agent — ask the product questions, get charts

<video src="https://github.com/user-attachments/assets/c0f4cbb3-3cd2-440a-8341-2ae2f7460fce" width="100%" controls>
  Your browser does not support the video tag.
</video>

▶️ **[Watch the analytics agent demo in HD on YouTube »](https://youtu.be/rBDNyOQKMRU)**

## Quick Start

The whole stack — frontend, backend, Postgres, Redis, S3-compatible object storage, and an analytics stack (ClickHouse, Dagster, Cube, Superset) — runs in Docker.

```bash
# 1. Clone & configure
git clone https://github.com/tam159/next-role.git
cd next-role
cp .env.example .env          # then fill in your API keys (see table below)

# 2. Launch everything
docker compose up -d

# 3. Find your host ports (set in .env, vary per machine)
docker ps                     # read the 0.0.0.0:<host>->... mappings

# 4. Open the app
#    Frontend UI      →  http://localhost:<FRONTEND_LOCAL_PORT>/
#    Backend API docs →  http://localhost:<LANGGRAPH_LOCAL_PORT>/docs
```

> 💡 **Pick your LLM in the app.** Open the in-app **Settings** dialog to set the main agent and subagent models — no rebuild needed. See **LLM configuration** below for recommended models and free / local options.

<details>
<summary><b>Environment variables</b> — what to put in <code>.env</code></summary>

<br/>

| Variable | Required | Purpose |
| --- | :---: | --- |
| `GOOGLE_API_KEY` | ✅ | Default main + subagent models |
| `TAVILY_API_KEY` or `TINYFISH_API_KEY` | ✅ | Web research (`hiring-recon`, JD-from-URL) — whichever provider `WEB_SEARCH_PROVIDER` selects |
| `WEB_SEARCH_PROVIDER` | preset | Web research provider: `tavily` (default) or `tinyfish` — see below |
| `LLAMA_CLOUD_API_KEY` | ✅ | Document parsing (LlamaParse) |
| `POSTGRES_PASSWORD` | ✅ | Local Postgres password |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | ⬜ | Alternative providers (swap at runtime) |
| `OPENAI_API_BASE` | ⬜ | Self-hosted / Azure / LM Studio endpoint |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_DEFAULT_REGION` | ⬜ | AWS Bedrock models |
| `LANGCHAIN_API_KEY` + `LANGCHAIN_TRACING_V2=true` | ⬜ | LangSmith tracing (recommended) |
| `AUTH_ENABLED` / `BETTER_AUTH_SECRET` / `LANGGRAPH_AUTH` | ⬜ | Multi-user auth (opt-in) — steps in [Authentication & multi-user](#authentication--multi-user) |
| `AUTH_EMAIL_PASSWORD_ENABLED` / `MODEL_OVERRIDE_ENABLED` / `QUOTA_*` | preset | Shared-deployment limits (Google-only login, model lock, usage quotas) — off by default, see below |
| `CAREER_AGENT_EXECUTE_APPROVAL` | preset | Human approval for the agents' shell tool, when one is enabled — see below |
| `CAREER_AGENT_BACKGROUND_RESEARCH` | empty | Pilot: company research runs in the background while you keep chatting — see below |
| `SANDBOX_PROVIDER` (+ `SANDBOX_E2B_*`, `SANDBOX_TEMPLATE`) | preset | Whether agents get a shell tool at all (`none`, default), and where it executes: host or isolated sandbox — see below |
| `FRONTEND_LOCAL_PORT` / `LANGGRAPH_LOCAL_PORT` / `POSTGRES_LOCAL_PORT` / `REDIS_LOCAL_PORT` / `OBJECT_STORE_LOCAL_PORT` | preset | Host port mappings |
| `OBJECT_STORE_*` | preset | Artifact object storage — see below |
| `CLICKHOUSE_*` / `DAGSTER_*` / `DBT_DOCS_LOCAL_PORT` / `CUBE_*` / `SUPERSET_*` / `ANALYTICS_RO_PASSWORD` | preset | Analytics stack (warehouse, orchestration, semantic layer, BI) — see below |
| `CLICKHOUSE_AGENT_PASSWORD` / `ANALYTICS_AGENT_ALLOWED_USERS` | generate / empty | The analytics agent's read-only warehouse login, and who may run it — see below |

**Shared deployment limits.** Off by default, so a local clone keeps every capability: any model, email + password and Google login, no usage caps. A public deployment turns them on through env vars alone. `AUTH_EMAIL_PASSWORD_ENABLED=false` makes login Google-only (the Better Auth endpoints are disabled, not just hidden). `MODEL_OVERRIDE_ENABLED=false` pins every run to the code defaults: the backend ignores per-run model choices and the Settings dialog hides the fields. `QUOTA_RUNS_PER_DAY` / `QUOTA_RUNS_PER_WEEK` cap runs per user, `QUOTA_USD_PER_DAY` / `QUOTA_USD_PER_WEEK` cap each user's estimated LLM spend (provider-reported tokens × list prices, subagents included), `QUOTA_GLOBAL_USD_PER_DAY` caps everyone together, and `QUOTA_MAX_CONCURRENT_RUNS` limits how many threads can have a run at once (messages queued on one thread don't add to it). Windows are rolling (24 hours / 7 days), and `0` disables a limit. Quotas are enforced when a run is created, in multi-user mode only: an over-quota user gets a `429` with the time they can start again, and the composer shows the runs left and locks when a limit is hit. The ledger is the `usage_ledger` Postgres table, created on first use. The production frontend build also sets `NEXT_PUBLIC_CONNECTION_SETTINGS_ENABLED=false`, which hides the Settings **Connection** fields and pins the backend URL, assistant and LangSmith key to the build-time values. The production setup that uses all three is [`deploy/vultr/`](deploy/vultr/README.md).

**Shell-command approval.** Only applies when `SANDBOX_PROVIDER` enables the shell (see **Sandbox** below). Risky `execute` (bash) commands pause in the UI for approve / edit / reject; a conservative read-only allowlist auto-approves trivial pokes. The gate applies in **both** sandbox modes below — isolation contains blast radius, not exfiltration or API misuse. On by default — set `CAREER_AGENT_EXECUTE_APPROVAL=false` only for offline evals or emergency rollback (env changes need `docker compose up -d backend` to recreate, not `restart`). Full policy in [`backend/agents/career_agent/README.md`](backend/agents/career_agent/README.md#human-in-the-loop-execute-approval).

**Background research (pilot).** With `CAREER_AGENT_BACKGROUND_RESEARCH=true`, `hiring-recon` runs on a thread of its own instead of holding up the chat: its card shows the work live and has its own Stop, and the agent picks the workflow up again when the report is in. Leave it empty to turn it off, and run `docker compose up -d backend` after a change. The resume and interview subagents start from the report, so they still run inside the chat. The production stack in `deploy/` doesn't register the graph, so the setting has no effect there. Details and limits in [`backend/ARCHITECTURE.md`](backend/ARCHITECTURE.md#9-known-limitations).

**Web research.** `WEB_SEARCH_PROVIDER` picks the backend behind `web_search` / `web_extract` (used by `hiring-recon`) and `extract_jd`. `tavily` (default) returns longer per-result content; `tinyfish` ([TinyFish](https://docs.tinyfish.ai/) Search + Fetch) returns short snippets, has no `finance` topic, and fetches at most 10 URLs per call. Results are normalized to one shape, so tools, skills and the Sources panel behave the same either way.

**Sandbox.** `SANDBOX_PROVIDER` decides whether the agents get the `execute` shell tool, and where it runs. `none` (default) gives them no shell at all: every workflow runs on the purpose-built tools, `rendercv` renders run as a fixed host subprocess inside `render_resume_pdf`, and the analytics agent draws every chart kind (box, violin, contour and 2D histograms included) through `create_chart` — nothing to approve, nothing to provision. Opt in when you want the analytics agent's Python fallback (dual axes, annotations, subplots): `local` executes on the backend host — right for local dev and a trusted team, zero extra moving parts. `e2b` runs every command in an isolated remote **microVM** over the E2B API: point `SANDBOX_E2B_API_URL` at a self-hosted [CubeSandbox](https://github.com/TencentCloud/CubeSandbox) (open source, Apache-2.0 — your data never leaves your infra; provisioning + template guide in [`deploy/cubesandbox/`](deploy/cubesandbox/README.md)), or leave it empty to use [E2B Cloud](https://e2b.dev) with the same code path. CubeSandbox requires its own Linux host (custom PVM kernel or native KVM), so it is reached over HTTP rather than run inside docker compose.

**Object storage.** Binary artifacts (uploads + rendered PDFs) live in S3-compatible object storage. Locally that's the compose `object-store` service (SeaweedFS) and the presets work as-is: S3 API on `OBJECT_STORE_LOCAL_PORT`, a browsable bucket UI on `OBJECT_STORE_UI_LOCAL_PORT`, and placeholder credentials that the local emulator accepts but doesn't enforce. For the cloud, point `OBJECT_STORE_ENDPOINT` / `OBJECT_STORE_BUCKET` / credentials at a managed bucket — AWS S3, GCS, Azure, or any S3-compatible store — with no code changes. Note: the `AWS_*` variables are reserved for Bedrock models; the object store reads only `OBJECT_STORE_*`.

**Analytics.** A self-contained analytics stack ([`docs/ideas/analytics-platform-plan.html`](docs/ideas/analytics-platform-plan.html) Phase 0) rides the same compose file: dlt extracts the operational Postgres into a ClickHouse warehouse (structure and metrics only — chat/CV text never lands there), dbt models it into star-schema marts, Cube serves the metric definitions, and Superset ships a seeded **NextRole Overview** dashboard (users, threads & runs, reliability, tokens + estimated cost), all orchestrated by Dagster on an hourly schedule. Fill the five `generate:` secrets in the analytics block of `.env`, then after first boot trigger the initial pipeline run once — `docker compose exec dagster-daemon dagster asset materialize --select "*" -m nextrole_analytics.definitions` (or "Materialize all" in the Dagster UI on `DAGSTER_LOCAL_PORT`) — and log into Superset on `SUPERSET_LOCAL_PORT` with `SUPERSET_ADMIN_USERNAME`/`SUPERSET_ADMIN_PASSWORD`. Cube's Playground is on `CUBE_LOCAL_PORT`, the generated dbt docs site (model/column catalog + lineage) on `DBT_DOCS_LOCAL_PORT`, ClickHouse's query UI on `http://localhost:<CLICKHOUSE_HTTP_LOCAL_PORT>/play`. Budget ~2–4 GB extra RAM; overview and screenshots in [`analytics/README.md`](analytics/README.md), developer guide in [`analytics/AGENTS.md`](analytics/AGENTS.md). Product analytics (PostHog) and LLM-trace storage (Langfuse) are deliberate follow-ups per the blueprint.

**Analytics agent.** A second agent, picked from the agent switcher in the top bar, answers questions about the product itself — activity, reliability, LLM cost, agent behaviour — by querying the warehouse above and drawing the answer. It reads the marts' own documentation (dbt descriptions, Cube metric definitions, ClickHouse schema) before writing SQL, and charts persist with the conversation, so reopening a thread months later still shows them. It connects as a dedicated ClickHouse user with SELECT on the marts and staging databases only, under a settings profile whose limits it cannot raise — generate `CLICKHOUSE_AGENT_PASSWORD` alongside the other analytics secrets. Because it reads every user's activity, access is an explicit allowlist: with auth on, list the user ids or emails allowed to run it in `ANALYTICS_AGENT_ALLOWED_USERS` (empty denies everyone; single-user deployments are unaffected). Details in [`backend/agents/analytics_agent/README.md`](backend/agents/analytics_agent/README.md).

Secrets live only in `.env` (gitignored); `gitleaks` runs on every commit.

</details>

<details>
<summary><b>LLM configuration</b> — pick your models, run it for free or local</summary>

<br/>

Models are swappable **at runtime** — no rebuild. Open the in-app **Settings** dialog and set **Main agent** / **Subagents** to a `<provider>:<model>` string (e.g. `openai:gpt-6.1-terra`); leave blank to use the defaults. Settings persist in your browser's local storage.

**Recommended:** Gemini Helium / 4.x, Claude Sonnet 5.x, or GPT-6.x — e.g. `google_genai:gemini-helium`, `anthropic:claude-sonnet-5-5`, `openai:gpt-6.1-terra`.

**Run it for free or fully local:**

- **Tavily** and **LlamaCloud** both include a generous monthly free tier, and **TinyFish** Search / Fetch are free within a daily allowance — plenty for local use.
- **Google AI Studio** offers a free tier for Gemini `flash` / `lite` models.
- **Fully local** — point `OPENAI_API_BASE` at [LM Studio](https://lmstudio.ai/) or [Ollama](https://ollama.com/) (both expose an OpenAI-compatible API) and fill your local model in the UI.

Output quality tracks the model you pick — smaller local models trade some quality for zero cost.

</details>

<details>
<summary><b>Dev workflow</b> — hot reload, restart, rebuild, stop</summary>

<br/>

- **Code edits** hot-reload in the frontend and backend containers — just save the file. `core-server` and the Dagster services need a `docker compose restart`.
- **Add a frontend dep:** `pnpm --dir frontend add <pkg>` → `docker compose restart frontend`
- **Add a backend dep:** `uv add <pkg>` → `docker compose up -d --build backend`
- **Change `.env`:** `docker compose up -d <service>` (recreates the container with the new values)
- **Stop:** `docker compose down` (add `-v` to wipe the DB, Redis, object-storage, warehouse, Dagster & Superset volumes)

</details>

## Architecture

NextRole runs **two agents in its own self-hosted agent server** on LangGraph + DeepAgents. The **career agent** handles intake, document processing, and the final battlecard; it delegates research, resume tailoring, and interview coaching to three declarative specialist subagents (defined in `subagents.yaml`, each with its own model, tools, and skills). The **analytics agent** answers product questions with read-only warehouse queries and persistent charts.

![NextRole architecture — career and analytics agents, self-hosted server, gRPC core-server, PostgreSQL, Redis, object storage, and ClickHouse](docs/images/next-role-architecture.png)

The backend executes the agents; `core-server` owns all persistence — metadata, checkpoints, memory, and schema migrations in PostgreSQL, plus the run queue and replayable event streams in Redis — and the backend reaches it only over gRPC. Uploads, PDFs, and charts persist in S3-compatible object storage. See the [backend architecture](backend/ARCHITECTURE.md) and [analytics guide](analytics/README.md) for the detailed flows.

## How It Works

A five-stage career preparation pipeline followed by ongoing edits. Stage 4 runs the resume tailor and interview coach **in parallel**; after generation, Stage 6 routes follow-up edits to whichever agent owns the target file.

![Career workflow — intake, document processing, research, parallel resume tailoring and interview coaching, battlecard generation, then targeted chat updates](docs/images/next-role-how-it-works.png)

The return arrow illustrates a targeted tailoring or coaching update. Other edits go to the agent that owns the affected file; they do not automatically rerun the full pipeline.

<details>
<summary><b>Stage-by-stage detail</b></summary>

<br/>

1. **Intake** — the agent asks for your CV, the JD (file, URL, or pasted text), your prep timeline, and any extra context.
2. **Process documents** — uploads are parsed to markdown via LlamaParse (`parse_document`); JD URLs are pulled via Tavily or TinyFish (`extract_jd`). Results land in `/processed/`, alongside a persisted intake note.
3. **Research** — the `hiring-recon` subagent gathers company + role intel and a match analysis → `/research/<resume>/<jd>.md`.
4. **Tailor & coach (parallel)** — `resume-tailor` rewrites the CV as a `rendercv` YAML and renders a PDF; `interview-coach` writes a structured prep doc (self-intro, one bank of STAR stories, and a short plan per round).
5. **Battlecard** — the main agent assembles a one-page-per-round JSON and renders it to a day-of PDF via WeasyPrint.
6. **Multi-turn updates** — ask for changes in chat; the owning agent reads the existing file, preserves everything you didn't name, and re-renders.

The full procedure (file layout, update routing, source-of-truth conventions) lives in **[`backend/agents/career_agent/README.md`](backend/agents/career_agent/README.md)**. Per-feature design docs are in **[`docs/prd/`](docs/prd/)** — an OKF knowledge bundle you can render as an interactive graph; see [`docs/prd/README.md`](docs/prd/README.md).

</details>

<details>
<summary><b>The DeepAgents stack</b> — an agent defined by filesystem primitives</summary>

<br/>

The agent's behavior is configured by files, not hardcoded — making it easy to read, diff, and extend:

| Primitive | Where | Role | When loaded |
| --- | --- | --- | --- |
| **Memory** | `CAREER_AGENT.md` | Per-stage procedure manual (semantic memory) | Always (system prompt) |
| **Skills** | `skills/<consumer>/<name>/SKILL.md` | Task workflows (procedural memory) | On demand, per consumer |
| **Subagents** | `subagents.yaml` | Specialist delegates → the `task` tool | Always |
| **Tools** | `tools.py`, `a2ui.py`, `quiz.py` + DeepAgents built-ins | `parse_document`, `extract_jd`, `render_resume_pdf`, `render_battlecard_pdf`, `list_files`, `show_ui` and `present_quiz` (interactive [A2UI](https://a2ui.org) cards in the chat), plus `read/write/edit_file`, `ls/glob/grep`, `delete`, plus `execute` when `SANDBOX_PROVIDER` enables a shell | — |
| **Filesystem** | `CompositeBackend` | Routes virtual paths to the right store (see below) | — |
| **Middleware** | `middleware.py`, `../steering.py` | `ModelOverrideMiddleware` (runtime LLM swap; opts Claude tool calls — direct API and Bedrock — into fine-grained arg streaming) + `UtcDatetimeMiddleware` + `SteeringMiddleware` (a queued message sent with **Send now** joins the active run) | — |

Subagents only receive the tools they opt into in YAML — tool whitelisting keeps `interview-coach`, for example, from inheriting the main agent's full toolset.

</details>

<details>
<summary><b>Memory &amp; storage architecture</b></summary>

<br/>

A single `CompositeBackend` gives the agent one virtual filesystem while routing each path prefix to the right physical store — Postgres for text artifacts, S3-compatible object storage for uploads and rendered PDFs (SeaweedFS locally; S3 / GCS / Azure in the cloud), and a default route for everything else: a plain filesystem by default (`SANDBOX_PROVIDER=none`, no shell), a host shell backend with `local`, or an isolated remote sandbox (CubeSandbox / E2B) with `e2b`.

```mermaid
flowchart LR
    Agent["Agent filesystem tools<br/>read_file · write_file · edit_file<br/>ls · glob · grep · execute (opt-in)"]
    CB{{"CompositeBackend<br/>routes virtual paths"}}
    Agent --> CB
    subgraph Shell["Default route · SANDBOX_PROVIDER"]
        SH["none (default): filesystem only, no execute ·<br/>local: host subprocess,<br/>/virtual/path → on-disk path ·<br/>e2b: remote E2B microVM<br/>(CubeSandbox self-hosted / E2B Cloud)<br/>renders run in a throwaway scratch dir"]
    end
    subgraph Store["StoreBackend · Postgres + pgvector"]
        ST["/memory/ · /processed/ · /research/<br/>/interview_coach/<br/>/large_tool_results/ · /workspace/"]
    end
    subgraph Obj["ObjectStoreBackend · S3-compatible<br/>SeaweedFS local · S3/GCS/Azure cloud"]
        OB["/upload/ · /tailored_resume/<br/>/interview_battlecard/"]
    end
    CB -->|default: shell + scratch| Shell
    CB -->|KV routes| Store
    CB -->|artifact routes| Obj
    Sem["Semantic memory · CAREER_AGENT.md"] -. loaded into system prompt .-> Agent
    Proc["Procedural memory · skills/*/SKILL.md"] -. loaded on demand .-> Agent
    Work["Working memory · LangGraph thread"] -. drives .-> Agent
    Store --- Epi["Episodic memory · persisted artifacts<br/>(incl. /memory/ auto-memory)"]
    Obj --- Epi
```

Mapped to memory types:

- **Working memory** — the live LangGraph conversation thread.
- **Semantic memory** — `CAREER_AGENT.md`, always in the system prompt.
- **Procedural memory** — `skills/*/SKILL.md`, loaded on demand.
- **Episodic memory** — persisted artifacts in Postgres + object storage, including *auto-memory*: standing preferences saved to the `/memory/` route and auto-applied across sessions.

</details>

<a name="authentication--multi-user"></a>

<details>
<summary><b>Authentication &amp; multi-user</b> — opt-in login &amp; per-user isolation</summary>

<br/>

NextRole runs **zero-login single-user by default** — `docker compose up` and start prepping, no accounts. Flip on **multi-user mode** for a shared or cloud deployment and every user gets private threads, files, and memory.

- **Login** — Google OAuth and/or email + password, via self-hosted [Better Auth](https://better-auth.com) inside the Next.js app (its tables live in your Postgres; no third-party auth vendor).
- **Isolation** — the agent server verifies a short-lived JWT (JWKS) on every request; threads/runs/crons are owner-scoped in SQL (unowned → `404`), and store namespaces + object keys are scoped per user (`users/<id>/…`). Design details in [`backend/ARCHITECTURE.md` §8](backend/ARCHITECTURE.md#8-authentication--multi-user).

**Enable it** — set these in `.env`, then `docker compose up -d frontend backend`:

1. `AUTH_ENABLED=true` and `BETTER_AUTH_SECRET=$(openssl rand -base64 32)`.
2. Create the Better Auth tables once (it owns `user` / `session` / `account` / `verification` / `jwks`, separate from `backend/storage/migrations/`). Pin the CLI (`auth` on npm) to the `better-auth` version in `frontend/package.json`. Inside the running `frontend` container (reuses its `.env` credentials; `--yes` is required because the container sets `CI=true`):
   ```bash
   docker compose exec frontend pnpm dlx auth@1.7.32 migrate --yes --config src/lib/auth/server.ts
   ```
   Or from the host:
   ```bash
   AUTH_DATABASE_URL="postgresql://<POSTGRES_USER>:<POSTGRES_PASSWORD>@localhost:<POSTGRES_LOCAL_PORT>/<POSTGRES_DB>" \
   BETTER_AUTH_SECRET=<same secret> \
     pnpm --dir frontend dlx auth@1.7.32 migrate --config src/lib/auth/server.ts
   ```
   If `frontend` already handled an auth request before migrating, run `docker compose restart frontend` — Better Auth caches the earlier `SCHEMA_MISMATCH` error in memory.
   **Upgrading a deployment that already has accounts:** back up the auth tables first (`pg_dump -t '"user"' -t account -t session -t verification -t jwks`). From Better Auth 1.6 the account schema is unchanged; run the `migrate` command above before starting the frontend on the new version. If the deployment ever ran **1.7.0–1.7.2**, it carries a `NOT NULL` `account.issuer` column that 1.7.3+ no longer writes, so every sign-up and account link fails until that column is relaxed. Run the cleanup script first. It is safe while 1.7.2 is still serving, and a no-op where the column never existed:
   ```bash
   docker compose exec -T postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -v ON_ERROR_STOP=1 -f - \
     < frontend/scripts/better-auth-1.7.3-relax-account-issuer.sql   # or: psql "$AUTH_DATABASE_URL" -f <script>
   ```
   The script drops the `(issuer, accountId)` unique index and the `NOT NULL` (the column stays, unused), and aborts (schema untouched) on duplicate `(providerId, accountId)` pairs. Confirm with `pnpm --dir frontend dlx auth@1.7.32 check schema --config src/lib/auth/server.ts` (same env as `migrate`). See [Better Auth's 1.7 upgrade guide](https://better-auth.com/docs/guides/1-7-upgrade-guide#account-identity-keeps-the-provider-key).
3. `LANGGRAPH_AUTH` — turns on backend enforcement. (Login without this is fine for trying the UI, but provides no isolation.) One line:

   ```env
   LANGGRAPH_AUTH={"path": "/deps/next-role/backend/agents/auth.py:auth", "disable_studio_auth": true, "openapi": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT", "description": "Better Auth session JWT. While signed in, the frontend's GET /api/auth/token returns one."}}, "security": [{"bearerAuth": []}], "paths": {"/ok": {"GET": []}, "/info": {"GET": []}, "/metrics": {"GET": []}, "/docs": {"GET": []}}}}
   ```

   The optional `"openapi"` block documents auth in the API reference: `/docs` gets a Bearer Token field for authenticated Test Requests (paste a JWT from the frontend's `GET /api/auth/token`), while the public meta endpoints (`/ok`, `/info`, `/metrics`, `/docs`) stay marked auth-free.
4. *Optional Google sign-in:* `AUTH_GOOGLE_ENABLED=true` + `GOOGLE_AUTH_CLIENT_ID` / `GOOGLE_AUTH_CLIENT_SECRET` (OAuth client redirect URI `http://localhost:<FRONTEND_LOCAL_PORT>/api/auth/callback/google`). Email + password works without it.

<details>
<summary><b>Cloud hardening checklist</b> — beyond enabling auth</summary>

<br/>

- **`REQUIRE_AUTH=true`** — the backend refuses to boot if `LANGGRAPH_AUTH` is missing, so a misconfigured deploy fails loudly instead of serving everyone's data.
- **HTTPS everywhere** — set `BETTER_AUTH_URL` / `AUTH_JWT_ISSUER` / `AUTH_JWT_AUDIENCE` to the public https origin, and `AUTH_JWKS_URL` to the in-network frontend URL the backend can reach.
- **Pin CORS** — `CORS_ALLOW_ORIGINS=https://your-frontend.example` (the default `*` is local-only).
- **Block the unauthenticated meta routes** at the ingress — `/metrics` leaks thread/run counts; also `/docs`, `/openapi.json`. `/info` exposes the server version, but the frontend reads its `stream_namespaces` and `stream_lifecycle` flags: return only those (see `deploy/vultr/Caddyfile`). Blocking it works too, but every run then streams all subagent events to the page.
- **Gate MCP / A2A** — authentication-only today (no per-resource authz), so disable via `LANGGRAPH_HTTP` `"disable_mcp": true` / `"disable_a2a": true` until audited.
- **Close the Studio backdoors** — never set `LANGSMITH_LANGGRAPH_API_VARIANT=local_dev` in production; `disable_studio_auth: true` (above) closes the header-based one.
- **Reverse proxy** must never forward a client-controlled root_path (the in-process `/noauth` loopback bypass stays internal-only).
- **Cap the spend** — `MODEL_OVERRIDE_ENABLED=false` and `QUOTA_*` (see "Shared deployment limits" under Environment variables). [`deploy/vultr/`](deploy/vultr/README.md) applies every item on this list.

</details>

</details>

<details>
<summary><b>Tech stack</b></summary>

<br/>

| Layer | Stack |
| --- | --- |
| **Backend** | Python 3.14 · LangChain v1 · LangGraph 1.x · DeepAgents · `uv` · served by NextRole's own self-hosted agent server ([`backend/ARCHITECTURE.md`](backend/ARCHITECTURE.md)) |
| **Agent I/O** | Tavily / TinyFish (web search) · LlamaParse / LlamaCloud (document parsing) · `rendercv` (resume → PDF) · WeasyPrint (battlecard → PDF) |
| **Frontend** | Next.js 16 · React 19 · TypeScript · Tailwind · `pnpm` · `@langchain/react` (v2 `useStream`) |
| **Data** | PostgreSQL 18 + pgvector · Redis 8 · S3-compatible object storage (SeaweedFS locally; S3 / GCS / Azure in the cloud) |
| **Infra** | Docker Compose (app services · PostgreSQL · Redis · object storage · ClickHouse · Dagster · dbt docs · Cube · Superset) |
| **Observability** | LangSmith |

</details>

<details>
<summary><b>Expose the agent</b> — MCP &amp; A2A</summary>

<br/>

Because NextRole ships its own **agent server** implementing the LangGraph Server API (see [`backend/ARCHITECTURE.md`](backend/ARCHITECTURE.md)), the `career_agent` assistant is also reachable by other tools and agents — no extra code:

- **MCP** — exposed as Model Context Protocol tools at **`/mcp`** (Streamable HTTP), usable by any MCP-compliant client. → [docs](https://docs.langchain.com/langsmith/server-mcp)
- **A2A** — Google's Agent2Agent protocol at **`/a2a/{assistant_id}`** (JSON-RPC 2.0; `message/send` + `message/stream`). → [docs](https://docs.langchain.com/langsmith/server-a2a)
- The full server API is browsable at the **`/docs`** endpoint of your deployment.

> In multi-user mode these endpoints are authentication-gated but not yet per-user authorized — disable them (`disable_mcp` / `disable_a2a`) in a shared deployment until that lands. See [`backend/ARCHITECTURE.md` §8](backend/ARCHITECTURE.md#8-authentication--multi-user).

![Connect to NextRole — browser streaming, MCP at /mcp, and A2A at /a2a/{assistant_id}, with the shared-deployment authorization boundary](docs/images/next-role-agent-expose.png)

</details>

<details>
<summary><b>Observability</b> — LangSmith tracing</summary>

<br/>

Set `LANGCHAIN_API_KEY` and `LANGCHAIN_TRACING_V2=true` in `.env`, and every run — each LLM call, tool call, and nested subagent — is traced at [smith.langchain.com](https://smith.langchain.com/) under the `LANGCHAIN_PROJECT` you configure. Optional, but invaluable for debugging the multi-agent flow.

</details>

<details>
<summary><b>Analytics platform</b> — from operational data to dashboards</summary>

<br/>

Dagster orchestrates an hourly ELT pipeline: **dlt** extracts operational PostgreSQL data into **ClickHouse bronze**, then **dbt** builds staging views and gold marts. **Superset** dashboards and **Cube** metrics read the marts; the analytics agent queries marts and staging directly with read-only SQL. Cube supplies metric definitions to the agent, while dbt docs supplies column meanings and lineage.

![Analytics platform illustration — Dagster orchestrates PostgreSQL extraction through dlt and dbt transformations in ClickHouse; curated data supports Superset, Cube, and the analytics agent](docs/images/next-role-analytics-platform.png)

The pipeline extracts **structure and metrics, not chat, CV, or JD bodies**. Some identifying metadata remains, so this is not an anonymous dataset. Token and cost figures depend on recorded usage coverage and should be treated as a lower bound. See the [analytics platform guide](analytics/README.md) for setup, dashboards, and data caveats.

</details>

<details>
<summary><b>Analytics agent</b> — questions, read-only SQL, and persistent charts</summary>

<br/>

Select **Analytics Agent** in the app to ask about activity, reliability, tool usage, or estimated LLM cost. It uses `describe_data` to read dbt descriptions, Cube metric definitions, and the ClickHouse schema before building queries. ▶️ [See it in action in the demo](#analytics-agent--ask-the-product-questions-get-charts).

![Analytics agent workflow illustration — discover metadata, choose built-in chart generation or a CSV and Python fallback, then store the chart and display it in the conversation](docs/images/next-role-analytics-agent.png)

Charts use `create_chart` to query and render directly — line, bar, area, scatter, pie, histogram, heatmap, box, violin, contour, 2D histogram, table and KPI. With a shell opted in (`SANDBOX_PROVIDER=local|e2b`), custom figures beyond those kinds use `run_sql(save_as=…)` to export CSV, `execute` for Python/Plotly work (approval-gated by default), then `create_chart(figure_path=…)` to publish the result. Chart artifacts persist in object storage and reappear when the thread is reopened.

With authentication enabled, access requires `ANALYTICS_AGENT_ALLOWED_USERS`; an empty allowlist denies everyone. The agent reads activity **across users**, while ClickHouse grants restrict it to SELECT on marts and staging with enforced query limits. See the [analytics agent guide](backend/agents/analytics_agent/README.md) for tools, access settings, and supported chart types.

</details>

## Roadmap

- 💤 **"Auto-dream" consolidation** — sleep-time compaction that prunes stale notes and merges insights into durable memory.
- 🔐 **Wider `execute` allowlist in sandbox mode** — remote sandboxes shipped (`SANDBOX_PROVIDER=e2b` → self-hosted [CubeSandbox](https://github.com/TencentCloud/CubeSandbox) or E2B Cloud); next, let sandboxed deployments auto-approve more than the conservative read-only list.
- 📊 **Agent evaluation** — LangSmith evals over the workflow (the `@pytest.mark.eval` marker is already reserved).
- 🎨 **Enhanced UI** — richer artifact editing, diff views, and inline regeneration.
- 🔌 **MCP / A2A examples** — sample integrations driving `career_agent` from external agents and IDEs.
- ☁️ **Cloud deployment** — a single-VPS production stack ships in [`deploy/vultr/`](deploy/vultr/README.md) (Caddy, Cloudflare R2, Google-only login, model lock, usage quotas); the hosted app runs it on Oracle Cloud ([`deploy/oracle/`](deploy/oracle/README.md)). Remaining: managed Postgres, presigned-URL delivery, and a multi-node layout.
- 🌐 **More sources & ATS-aware tailoring** — pluggable retrievers + keyword/ATS optimization passes.

## Limitations

> Multi-user mode isolates data. The default `SANDBOX_PROVIDER=none` gives agents no shell; if you opt into one before opening signups to untrusted users, use `e2b`, not `local`.

- 🔒 **The opt-in local shell runs on the host** — with `SANDBOX_PROVIDER=local`, `execute` commands run via `subprocess` on the backend host (HiL-gated). Safe locally and for a trusted team; for untrusted multi-tenant use pick `e2b` so every command runs in an isolated microVM ([`deploy/cubesandbox/`](deploy/cubesandbox/README.md)), or keep the default `none`.
- 🧪 **LLM evals deferred** — current tests are unit + local-DB integration; automated quality evals aren't wired up yet.
- 🧠 **Personalization is preferences-only** — the agent persists and auto-applies the preferences you *state* across sessions, but doesn't yet infer your style/history on its own or consolidate memory over time (see [roadmap](#roadmap)).
- ⏱️ **Latency** — a full run makes several LLM and tool calls across multiple agents; expect minutes, not seconds.

## 🗺️ Explore the codebase graph

This repo ships a pre-built architecture knowledge graph in [`.ua/`](.ua) — the whole codebase mapped by [Understand-Anything](https://github.com/Egonex-AI/Understand-Anything) into files, functions, and their relationships, grouped into architectural layers, with a guided tour. Browse it as an interactive dashboard:

<details>
<summary><b>Open the dashboard</b> — one command, nothing to install</summary>

<br/>

```bash
# From the repo root — needs only Node.js (no install, no clone, no build):
npx --yes "https://github.com/Egonex-AI/Understand-Anything/releases/latest/download/understand-anything-viewer.tgz" .
```

Open the printed `🔑 Dashboard URL` (include the `?token=…` — the plain URL hits an access gate).

> Using Claude Code? Install the [understand-anything](https://github.com/Egonex-AI/Understand-Anything) plugin and run `/understand-dashboard` in this repo instead.

The graph is **for humans**: AI coding assistants are configured to ignore `.ua/` (Claude Code deny rules, `.cursorignore`, a `AGENTS.md` instruction) so they keep reading the real source instead of a large generated snapshot.

![NextRole codebase knowledge graph — architectural layers, dependencies, and project stats in the Understand-Anything dashboard](docs/images/next-role-understand-anything.png)

*Illustrative dashboard screenshot from July 2026; use the local viewer for the checked-in graph.*

</details>

The same treatment exists for the product's *design history*: every feature ships with a PRD in [`docs/prd/`](docs/prd/) — an [OKF](https://github.com/GoogleCloudPlatform/open-knowledge-format) knowledge bundle whose committed interactive graph (`docs/prd/viz.html`) maps how features extend and supersede each other. The codebase graph maps the *code*; the PRD graph maps the *decisions*. See [`docs/prd/README.md`](docs/prd/README.md) to browse or regenerate it.

## Contributing

PRs and issues are welcome! Start with **[`CONTRIBUTING.md`](CONTRIBUTING.md)** — it walks through the fork → PR workflow, local setup, the CI quality gate (hygiene + code quality + backend tests + frontend tests), testing, and conventions. Stack-specific details live in [`backend/AGENTS.md`](backend/AGENTS.md), [`frontend/AGENTS.md`](frontend/AGENTS.md), and [`analytics/AGENTS.md`](analytics/AGENTS.md); commits follow [Conventional Commits](https://www.conventionalcommits.org/).

New here? Issues labelled [`good first issue`](https://github.com/tam159/next-role/labels/good%20first%20issue) are a gentle place to start, and questions are welcome in [Discussions](https://github.com/tam159/next-role/discussions).

## License

[MIT](LICENSE) © 2026 Tam Nguyen

## Acknowledgements

Built on [DeepAgents](https://github.com/langchain-ai/deepagents), [LangChain / LangGraph / LangSmith](https://github.com/langchain-ai), [rendercv](https://github.com/rendercv/rendercv), [WeasyPrint](https://github.com/Kozea/WeasyPrint), [Tavily](https://tavily.com/), and [LlamaIndex / LlamaParse](https://github.com/run-llama/llama_index).
