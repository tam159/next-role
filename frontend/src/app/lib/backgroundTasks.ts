import { type BaseMessage, getNotificationMetadata, isAIMessage } from "@langchain/core/messages";
import type { Client, Run } from "@langchain/langgraph-sdk";
import type { SubAgent } from "@/app/types/types";
import { extractStringFromMessageContent, formatDuration } from "@/app/utils/utils";

/** The main agent's tool that starts a subagent on a thread of its own. */
export const START_BACKGROUND_TOOL_NAME = "start_async_task";

/** Graph ids of the subagents that run this way (`career_agent/background.py`). */
const GRAPH_IDS: Record<string, string> = { "hiring-recon": "hiring_recon" };

export const backgroundGraphId = (subagentName: string): string =>
  GRAPH_IDS[subagentName] ?? subagentName;

/** What the main agent knows of a background subagent, kept in `values.async_tasks`. */
export interface BackgroundTask {
  /** Also the id of the subagent's thread. */
  task_id: string;
  agent_name: string;
  status: string;
}

export type BackgroundTasks = Record<string, BackgroundTask>;

/** Statuses the main agent doesn't check again. */
const SETTLED: Record<string, SubAgent["status"]> = {
  success: "completed",
  error: "error",
  timeout: "error",
  cancelled: "incomplete",
  interrupted: "incomplete",
};

/** How the task ended as far as the main agent was told, or undefined if it wasn't yet. */
export const settledStatus = (task: BackgroundTask | undefined): SubAgent["status"] | undefined =>
  task ? SETTLED[task.status] : undefined;

/** The id in the start tool's answer. An answer without one is a refused start. */
export function startedTaskId(result: string | undefined): string | undefined {
  return /task_id: ([0-9a-f-]{36})/.exec(result ?? "")?.[1];
}

/**
 * Whether a run "failed" only because someone stopped it. Its stream reports that
 * as `UserInterrupt`; the saved thread has the step that was cut off, as `CancelledError`.
 */
function wasStopped(error: unknown): boolean {
  const { name, message } = (error ?? {}) as { name?: string; message?: string };
  return /\b(UserInterrupt|UserRollback|CancelledError)\b/.test(
    `${name} ${message} ${String(error)}`
  );
}

/**
 * The status shown for a subagent whose end the main agent wasn't told yet,
 * read from the subagent's own thread.
 */
export function liveStatus(thread: {
  messages: BaseMessage[];
  isLoading: boolean;
  isThreadLoading: boolean;
  error: unknown;
}): SubAgent["status"] {
  if (thread.isLoading || thread.isThreadLoading) return "active";
  if (thread.error) return wasStopped(thread.error) ? "incomplete" : "error";
  const last = thread.messages.at(-1);
  // Its run hasn't started, or this page hasn't caught up with it.
  if (!last || last.type === "human") return "pending";
  const isAnswer = isAIMessage(last) && (last.tool_calls ?? []).length === 0;
  return isAnswer ? "completed" : "incomplete";
}

/** A subagent's last words, which are its report to the main agent. */
export function finalAnswer(messages: BaseMessage[]): string | undefined {
  const last = messages.at(-1);
  if (!last || !isAIMessage(last) || (last.tool_calls ?? []).length > 0) return undefined;
  return extractStringFromMessageContent(last) || undefined;
}

/** What a message that reports on a background subagent says, or null for any other message. */
export function backgroundNotice(message: BaseMessage): { name: string; status: string } | null {
  const metadata = getNotificationMetadata(message);
  if (metadata?.source !== "async_subagent") return null;
  const event = (metadata.data ?? {}) as { agent_name?: string; status?: string };
  return { name: event.agent_name ?? "Subagent", status: event.status ?? "" };
}

const isInFlight = ({ status }: Pick<Run, "status">) =>
  status === "running" || status === "pending";

/** Whether the server still has work for a background subagent. */
export async function isStillWorking(client: Client, taskId: string): Promise<boolean> {
  return (await client.runs.list(taskId)).some(isInFlight);
}

/**
 * How long a background subagent worked, from the times the server keeps for its
 * runs, so it is right after a reload too. A follow-up from the main agent adds a
 * run. Undefined while one is still going, null if they took less than a second.
 */
export async function backgroundDuration(
  client: Client,
  taskId: string
): Promise<string | null | undefined> {
  const runs = await client.runs.list(taskId);
  if (runs.some(isInFlight)) return undefined;
  const total = runs.reduce(
    (sum, run) => sum + Date.parse(run.updated_at) - Date.parse(run.created_at),
    0
  );
  return total >= 1000 ? formatDuration(new Date(0), new Date(total)) : null;
}

/** Stops the runs in flight on a background subagent's thread. */
export async function stopBackgroundTask(client: Client, taskId: string): Promise<void> {
  // By id: `cancelMany({ status })` would cancel the user's runs on every thread.
  const runs = await client.runs.list(taskId);
  const inFlight = runs.filter(isInFlight);
  // Waiting ones first, so none starts when the running one ends.
  inFlight.sort((a, b) => Number(a.status === "running") - Number(b.status === "running"));
  for (const run of inFlight) await client.runs.cancel(taskId, run.run_id);
}
