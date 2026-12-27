---
type: PRD
title: "Background Research — keep chatting while hiring-recon works"
description: "An off-by-default pilot runs hiring-recon as its own graph on its own thread, so the chat stays usable during research and the agent resumes the workflow when the report lands; it also makes in-process SDK clients work on our server and saves every subagent's duration."
tags: [agent, backend, frontend, subagents]
timestamp: '2026-12-26T23:47:48+07:00'
status: "shipped"
scope: "career agent research stage, agent server in-process client, run quota, thread deletion, subagent cards"
version: v1
---

**Extends:** [Chat Message Queue & Steering](36_message_queue_and_steering.md), [Own the agent server — drop the langchain/langgraph-api base image](21_own_agent_server.md), [Shared-Deployment Limits & Single-VPS Cloud Stack](34_shared_deployment_limits.md)

# Why

A subagent runs inside the main agent's `task` call, so the chat waits for it. In local history a subagent call took 45 s at the median and about two minutes at the 90th percentile. [Queueing and steering](36_message_queue_and_steering.md) made that wait less rigid, but a message still can't be answered until the subagent is done.

`deepagents` has async subagents for this, and research showed our server could run them after one fix. Only `hiring-recon` gains from it: it is slow web research, and the user has useful things to do meanwhile (fill in the intake form, ask about the JD). `resume-tailor` and `interview-coach` start from its report and are what the user is waiting for, so they stay in `task`. A full prep run therefore barely gets faster. The gain is that the chat isn't blocked.

# What the user sees

Nothing changes unless `CAREER_AGENT_BACKGROUND_RESEARCH=true`. With it on, the agent starts the research, says so in a sentence and ends its turn.

- **The card** looks like any subagent card, plus "in the background" and its own **Stop** while it works. Tool calls stream in live, also after a reload, and found pages reach Workspace > Sources.
- **When it ends**, a quiet line ("hiring-recon finished", "didn't finish", "was stopped") marks the spot, and the agent carries on by itself: it sums up the report and shows the tailoring checklist.
- **New information mid-research**, such as the submitted intake form, is passed on to the subagent, which continues from what it had.
- **The composer's Stop** ends the research too. Interrupt ([PRD 36](36_message_queue_and_steering.md)) doesn't.
- **Durations** now survive a reload on every subagent card, whether the pilot is on or off. Before, only the page that had watched a subagent run could show its time.

Deliberately absent: a toggle in Settings, and any trace of the notification's text. The server delivers it as a user message, which the user never wrote.

# How — the key architectural choices

**The background subagent is an ordinary run on an ordinary thread.** `hiring_recon` is registered as a graph and started with deepagents' `start_async_task`. Ownership, queueing, streaming, cancelling and per-user storage then come from the server as they are. When it ends, deepagents hands the result to a busy main agent before its next model call, or wakes an idle one with a new run. An in-process background task would have needed its own version of all of that, and would die with the worker.

**The SDK's in-process client is fixed at the server, not at each caller.** `langgraph_sdk.get_client()` finds the local server by importing `langgraph_api.server`, which doesn't exist here, so every launch failed with `'NoneType' object is not callable`. `server/api/sdk_loopback.py` registers the two names it asks for. This replaces the client that PRD 36 built by hand, because deepagents makes its own clients and couldn't use ours.

**Quotas trust the transport, not the request.** Runs an agent starts belong to a message that was counted already, so they skip the run and concurrency limits but not the spend limits. `is_in_process_call()` reads a mark set by our own loopback transport, which no outside request can carry. Without the exemption, production's `QUOTA_MAX_CONCURRENT_RUNS=1` refuses every launch.

# Files of interest

| Concern | Path |
|---|---|
| Setting, graph id, "is the graph registered" check | `backend/agents/career_agent/background.py` |
| Background graph and the main agent's switch | `backend/agents/career_agent/agents.py` (`build_background_research_agent` ~188, `build_career_agent` ~222) |
| Extra procedures for the main agent | `backend/agents/career_agent/BACKGROUND_RESEARCH.md` |
| In-process client and the trusted mark | `backend/server/api/sdk_loopback.py`, installed by `backend/server/api/__init__.py` |
| Quota exemption | `backend/agents/auth.py` (`authorize_create_run`), `backend/agents/usage.py` (`check_and_record_run`, `_ACTIVE_SQL`) |
| Deleting a chat takes its subagent threads along | `backend/server/core_server/servers/threads.py` (`ThreadsServer.Delete`) |
| Saved durations for `task` subagents | `backend/agents/subagent_timing.py` |
| Background card and its own stream | `frontend/src/app/components/BackgroundSubagentCard.tsx`, shared body `SubagentCardView` in `SubagentCard.tsx` |
| Status, notice, duration and stop helpers | `frontend/src/app/lib/backgroundTasks.ts` |
| Graph registration from the same variable | `docker-compose.yml` (`LANGSERVE_GRAPHS`) |
| Server notes and known limits | `backend/ARCHITECTURE.md` §4 and §9 |

# Decisions worth remembering

- **Off means identical.** The setting swaps one subagent spec and adds one memory file, and the graph is registered only when the variable isn't empty. The off-state prompt and tools were compared byte for byte with `main`. The instructions live in a separate `BACKGROUND_RESEARCH.md`, loaded after `CAREER_AGENT.md`, so that file needs no conditional wording.
- **The setting is ignored where the graph isn't registered.** Every launch would fail there, so `background_research_enabled()` logs a warning and research runs in the chat as usual.
- **Same subagent, built differently.** It is created with `create_deep_agent` because only deep agents tell their starter when they end. That also brings in a `task` tool, and `execute` where a shell is enabled. `HideToolsMiddleware` keeps both from the model, since nobody could approve a command in the background. Its `name` is load-bearing: without it, model overrides would treat it as the main agent.
- **A run context doesn't mean "called by an agent".** The first exemption checked whether `get_config()` worked. `EnsureStoreAccessible` gives every HTTP request a run context, so every user message was silently exempt from the limits. Unit tests passed; the run row of a live test gave it away.
- **Never `cancelMany({ status })`.** It cancels the user's runs on every thread. `stopBackgroundTask` lists one thread's runs and cancels them by id.
- **A stream that ended doesn't mean the work did.** Passing on new instructions *replaces* the subagent's run. `useStream` stops following the old run and then connects to listen for new ones, and misses one that begins in between. The card then said "Incomplete", without Stop, for the whole second run. It now asks the server before showing that, and loads the thread again if work goes on.
- **A stopped run looks like a failed one, in two ways.** The live stream reports `UserInterrupt`, the reloaded thread `CancelledError()`. `wasStopped` knows both, so a stop never shows as "Failed".
- **One followed thread per card, and only while needed.** Each followed thread holds a connection, and browsers allow six to one HTTP/1.1 host. The card stops following once the main agent knows the result, and it reports sources upward so that Workspace doesn't open a second stream.
- **A notification is not the user's answer.** An open A2UI card ([PRD 35](35_a2ui_agent_composed_cards.md)) locks when a human message follows it. Research that finished while the intake form was open would have locked the form, so `ChatInterface` skips notices there.
- **Durations are stored where the model can't see them.** `SubagentTimingMiddleware` adds `duration_ms` to the artifact of the `task` result, next to the `checkpoint_ns` that deepagents and the SDK keep there. Background subagents need none of it: the server records when their runs start and end.
- **Deletion cascades by metadata, within the caller's own threads.** Subagent threads name their parent in `parent_thread_id`, which any client can write. `Delete` applies the caller's ownership filter to them too, so forged metadata can't reach someone else's thread.

# Deferred (intentional non-goals for v1)

- **Production.** `deploy/` doesn't register the graph, so the setting does nothing there. Revisit after using the pilot locally for a while.
- **`resume-tailor` and `interview-coach` in the background.** They need the finished report, and edits made in the chat could clash with files they are writing.
- **Guaranteed delivery of the result.** The main agent hears of it only at its next run if both finish at the same instant (5 of 244 tries aimed at that moment), if its last run was stopped while the subagent kept going, or if a spend limit refuses the wake-up. The report is saved either way. Closing the gap needs a check after the subagent's run has ended, outside the run.
- **Approvals inside a background subagent.** It never gets the shell, so none can come up. A subagent that needs one would need a place in the UI to answer on its own thread.
- **The UI's step limit.** `RECURSION_LIMIT` reaches the wake-up run but not the subagent.
- **Durations for older chats.** Nothing recorded them.
- **Untested:** separate API and worker processes, and a server shutdown while research runs.

# How to verify end-to-end

1. `docker compose restart core-server` (no hot reload), then `CAREER_AGENT_BACKGROUND_RESEARCH=true docker compose up -d backend`.
2. Give the agent a CV and a JD. The `hiring-recon` card reads "Running in the background", and a question sent meanwhile is answered at once.
3. Submit the intake form while it runs. The card stays "Running" with its Stop, although `SELECT status, multitask_strategy FROM run` shows one `interrupted` run and a new `interrupt` one on the subagent's thread.
4. Wait. "hiring-recon finished" appears, then a summary and the tailoring checklist, without a message from you. Reload: every card keeps its duration.
5. Start another research and press **Stop** on the card, then repeat with the composer's Stop. The card reads "Incomplete", also after a reload.
6. `SELECT metadata->>'started_by_agent' FROM run` is `true` for the subagent's and wake-up runs, and null for your own messages.
7. `docker compose up -d backend` without the variable: `hiring-recon` is back in `task`, and `LANGSERVE_GRAPHS` in the container lists two graphs.
8. `cd backend && uv run pytest`, `uv run pytest -m integration tests/server/test_core_data_plane.py tests/test_usage_integration.py`, and `pnpm --dir frontend test`.
