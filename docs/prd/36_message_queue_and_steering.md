---
type: PRD
title: "Chat Message Queue & Steering — send now without cutting work off"
description: "Messages sent while the agent works queue on the server by default; Send now has the main agent read one after its current step or subagent, inside the same run, while a separate Interrupt cuts that step off and Stop hands queued text back to the composer."
tags: [frontend, backend, agent, streaming]
timestamp: '2026-12-26T17:02:01+07:00'
status: "shipped"
scope: "chat composer + useChat, both agents' middleware, core-server cancel, run quota"
version: v1
---

**Extends:** [@langchain/react migration + subagent streaming re-enable](18_langchain_react_migration.md), [Own the agent server — drop the langchain/langgraph-api base image](21_own_agent_server.md), [Shared-Deployment Limits & Single-VPS Cloud Stack](34_shared_deployment_limits.md)

# Why

The composer locked for the whole run, and a run that delegates to subagents takes minutes. The only way to correct one ("focus on the backend role") was Stop, which threw away the step in progress, then retyping. Our agent server ([PRD 21](21_own_agent_server.md)) already implemented all four LangGraph double-texting strategies (`enqueue`, `reject`, `interrupt`, `rollback`); the UI just never let a second message through.

None of the four is what a user usually wants, though. `enqueue` waits for the whole run and `interrupt` kills the current step. What coding tools call *steering*, where the agent finishes what it is doing and then reads the message in the same run, exists in LangChain's Managed Agents but not in open-source `deepagents` (checked at 0.7.56) or the Agent Server, so it is built here.

# What the user sees

While the agent works the composer stays open, and the hint reads "Enter to queue · ⌘+Enter to send now" (Ctrl elsewhere). The send button sits beside Stop once there is text.

- **Enter** queues. Queued messages are listed above the composer, oldest first, each with a remove button, and run in order after the current run. They survive a reload and switching threads.
- **Send now**, on the next message in line, or ⌘/Ctrl+Enter for the whole queue plus the draft. The row shows a spinner and "Sending after the current step". The message then appears in the conversation between the agent's steps, and the same run carries on.
- **Interrupt** replaces Send now on the first row while it waits, because a step can be a subagent that takes minutes. It ends the current run, keeping finished steps, and the server starts the next queued message.
- **Stop** ends everything and puts queued text back in the composer, ahead of any draft.

If the agent is already writing its final answer, no further step exists to join, so the message runs as its own turn right after. A refused message (quota, network) gives its text back with a toast. The composer still locks while a command approval is pending ([PRD 29](29_execute_tool_hitl_approval.md)), and A2UI cards ([PRD 35](35_a2ui_agent_composed_cards.md)) still can't be answered mid-run.

Deliberately absent: reordering, editing in place, and a setting for the default behavior.

# How — the key architectural choices

**A queued message is always a real pending run; steering only moves its input.** The SDK's server queue creates the run with `multitask_strategy="enqueue"`. Send now writes a mark to the KV store at `("steering", <thread_id>)` keyed by run id, and `SteeringMiddleware.abefore_model` on the main agent looks for marks before each model call. For each marked run, oldest first, it cancels the pending run with `reason=taken` and returns its messages as a state update. An in-memory or app-level inbox was the obvious alternative, but then a message that misses its window is lost. Here every failure (the run ends first, the server is unreachable, the mark is stale) leaves an ordinary pending run that starts by itself.

**"Taken" has to be atomic, and the server didn't make it so.** Between the middleware's lookup and its cancel, the active run can be interrupted and the queued run can start. The API layer accepted `reason=taken`, but `core_server` treated it as a normal cancel and would have killed the user's message mid-answer. `RunsServer.Cancel` now takes only rows still `pending` and answers `NOT_FOUND` otherwise, matching the documented Agent Server contract. So a message can never both join a run and start its own.

**Gentle by default, destructive only on request.** The first version of Send now stopped the current run. A survey changed that: Cursor queues on Enter and its Send now delivers "at the agent's next tool call"; Claude Code and VS Code also deliver between steps, and VS Code keeps "Stop and Send" as a separate action. Hence two controls, with Interrupt appearing only once waiting has become the user's problem.

# Files of interest

| Concern | Path |
|---|---|
| Steering middleware, mark namespace, in-process server client | `backend/agents/steering.py` (`_take` ~84, `SteeringMiddleware` ~124) |
| Wiring, main agents only | `backend/agents/career_agent/agents.py`, `backend/agents/analytics_agent/agents.py` |
| Pending-only `reason=taken` | `backend/server/core_server/servers/runs.py` (`RunsServer.Cancel`, lines ~547–576) |
| Concurrency limit that ignores the run's own thread | `backend/agents/usage.py` (`_ACTIVE_SQL` ~320, `check_and_record_run` ~386), `backend/agents/auth.py` (`authorize_create_run`) |
| Queue state, Send now, Interrupt, Stop, thread-switch guard | `frontend/src/app/hooks/useChat.ts` (lines ~84–155 and ~485–525) |
| Writing the mark | `frontend/src/app/lib/steering.ts` (`requestSteer`) |
| Queue list and composer | `frontend/src/app/components/QueuedMessages.tsx`, `frontend/src/app/components/ChatInterface.tsx` (`handleKeyDown`) |
| Design spec, server notes | `frontend/DESIGN.md` (`queued-messages`), `backend/ARCHITECTURE.md` §4 |
| Tests | `backend/tests/test_steering.py`, `backend/tests/server/test_cancel_taken.py`, `backend/tests/test_usage_integration.py`, `frontend/src/app/hooks/useChat.stream.test.tsx` |

# Decisions worth remembering

- **Never resubmit a queued message with `multitaskStrategy: "interrupt"`.** That strategy cancels every in-flight run on the thread, so the rest of the queue would vanish. Interrupt calls `stream.stop()` instead: only the current run ends, the server starts the next pending one, and no second run is charged to the quota.
- **Stop empties the queue before it stops the run.** In the other order the server starts the next queued message the moment the run ends, and Stop would look broken.
- **The mark lives in the store, not in run metadata.** Managed Agents flag a run with `steer: true` when it is created. Our user decides *after* queueing, and the API has no way to edit a pending run. Recreating the run would charge the quota twice and lose its place in line.
- **Main agent only.** A subagent finishes the task it was given, and its caller reads the message afterwards. `SteeringMiddleware` must stay out of `_SUBAGENT_DEFAULT_MIDDLEWARE`; a test checks it.
- **`before_model`, not `wrap_model_call`.** The wrapper can only add messages after the model's reply, which puts the user's message in the wrong place. The cost is one more graph step per turn, so `RECURSION_LIMIT` went from 100 to 125 to keep the same number of turns.
- **The in-process client is built by hand.** `langgraph_sdk.get_client()` finds the local server by the module name `langgraph_api.server`, which is `server.api.server` here, and otherwise falls back to a transport with no app. `_server_client()` passes the app explicitly. It uses `/noauth`, so it must only ever be given the active run's own thread id.
- **Switching threads gets a fresh stream engine.** The SDK cancels the messages it queued when its engine leaves a thread, silently losing them. `useChat` bumps `engineEpoch` through `defaultHeaders`, which the SDK compares to decide whether to rebuild but never sends, because `client` is set. It looks like a hack because it is one; the real-engine test fails without it.
- **A thread's own queue is not concurrency.** `QUOTA_MAX_CONCURRENT_RUNS` counted pending runs, so production's limit of 1 ([PRD 34](34_shared_deployment_limits.md)) would have refused every queued message with a 429. It now counts the owner's *other* threads with a run in flight.
- **Taken messages leave the queue by message id.** The SDK keeps listing a run after it was taken. `sendMessage` mints the message id itself, so a queue entry whose message already shows in the conversation can be hidden and dropped.
- **A core-server upgrade must re-apply the `taken` rule.** Upstream 0.20.7 still documents "cancellation behavior is unchanged". `test_cancel_taken.py` is the tripwire.

# Deferred (intentional non-goals for v1)

- **Steering a running subagent.** It would need subagents that run in the background on their own threads. Research found our server can support them after a small fix to in-process launches, but quotas, Stop and the subagent cards need work first.
- **Taking a message after the final answer inside the same run.** Managed Agents loop back to the model for it. Here it starts its own run at once, which looks the same to the user.
- **Refunding the daily quota for a removed message.** The ledger counts a run when it is created. Revisit if users hit the limit this way.
- **Holding the queue while an approval is pending.** If a run pauses for a command approval with a message queued, that message starts and dismisses the approval. This fails safe (the command never runs) and needs the opt-in shell tool.
- **Telling steered runs apart in analytics.** They show as `interrupted` in `fct_run`. `run.cancel_reason` starts with `taken:` for them, but the pipeline does not load that column yet.

# How to verify end-to-end

1. `docker compose up -d`, and `docker compose restart core-server` if it was already running, because it has no hot reload.
2. Ask for work with many steps: "Write six short notes as /workspace/note-1.md to note-6.md, exactly one file per step." While it runs, type "write the remaining notes in French", press Enter, then **Send now**.
3. The row shows "Sending after the current step", then the message appears between tool calls. Earlier notes stay in English and later ones are French.
4. `SELECT status, cancel_reason FROM run WHERE thread_id = '…' ORDER BY created_at` shows one successful run, plus an `interrupted` one whose reason starts with `taken:`. No row is left in `store` under a `steering` prefix.
5. Repeat while a subagent is running: its card reaches **Complete** before the message appears.
6. Queue two messages, reload, open another thread and come back: both are still there. Stop puts both texts in the composer. With one waiting after Send now, **Interrupt** starts it within seconds.
7. `cd backend && uv run pytest`, `uv run pytest tests/test_usage_integration.py -m integration`, and `pnpm --dir frontend test`.
