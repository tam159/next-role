import { BaseCallbackHandler } from "@langchain/core/callbacks/base";
import { isGraphBubbleUp, isParentCommand } from "@langchain/langgraph";

// serde's shape for an error the server hides (`HIDDEN_ERROR` in `lifecycle.py`):
// a JS error's `name` and message are whatever user code set, so neither is sent.
const HIDDEN_ERROR = { error: "Error", message: "An internal error occurred" };

/** The id of the task a namespace segment runs in: `<node>:<task_id>`. */
function taskIdOf(segment: string | undefined): string {
  if (segment == null || !segment.includes(":")) return "";
  return segment.slice(segment.lastIndexOf(":") + 1);
}

/** The id of the one tool call a task runs, in the shapes agents pass it. */
function toolCallIdOf(input: unknown): string | undefined {
  let calls = input;
  if (calls != null && typeof calls === "object" && !Array.isArray(calls)) {
    const record = calls as Record<string, unknown>;
    calls = [record.tool_call ?? record.lg_tool_call];
  }
  if (!Array.isArray(calls) || calls.length !== 1) return undefined;
  const call: unknown = calls[0];
  if (call == null || typeof call !== "object") return undefined;
  if (!("name" in call) || !("args" in call)) return undefined;
  const { id } = call as { id?: unknown };
  return typeof id === "string" ? id : undefined;
}

/**
 * `ns` without the `|<n>` langgraph appends when a task runs a subgraph again
 * (`_subgraph_ns` in `lifecycle.py`): a retry still runs that task's subgraph.
 */
function subgraphNs(ns: string[]): string[] {
  let end = ns.length;
  while (end > 0 && /^\d+$/.test(ns[end - 1])) end -= 1;
  return ns.slice(0, end);
}

/** The namespace of the graph a task's chain runs in, without `@task` call segments. */
function graphNamespace(metadata: Record<string, unknown>): string[] {
  const ns = String(metadata.langgraph_checkpoint_ns).split("|");
  let path = metadata.langgraph_path;
  let drop = 1;
  while (
    Array.isArray(path) &&
    path.length === 4 &&
    path[0] === "__pregel_push" &&
    path[3] === true
  ) {
    drop += 1;
    path = path[1];
  }
  return ns.slice(0, Math.max(ns.length - drop, 0));
}

/**
 * `lifecycle` events for a run without `stream_subgraphs`, from the chain
 * callbacks every task fires, under the server's rules (`ChainLifecycle` in
 * `lifecycle.py`): a subgraph starts with the first chain in its namespace and
 * ends with the task that owns that namespace.
 */
export class ChainLifecycle extends BaseCallbackHandler {
  name = "chain_lifecycle";

  readonly events: { event: "lifecycle"; data: Record<string, unknown> }[] = [];

  private taskByRun = new Map<string, string>();

  private runByTask = new Map<string, string>();

  private toolCallIds = new Map<string, string>();

  private open = new Map<string, string[]>();

  constructor() {
    super({
      ignoreLLM: true,
      ignoreRetriever: true,
      ignoreAgent: true,
      ignoreCustomEvent: true,
      _awaitHandler: true,
    });
  }

  handleChainStart(
    _chain: unknown,
    inputs: unknown,
    runId: string,
    _parentRunId?: string,
    tags?: string[],
    metadata?: Record<string, unknown>,
    _runType?: string,
    runName?: string,
  ) {
    if (metadata?.langgraph_checkpoint_ns == null) return;
    if (tags?.includes("langsmith:hidden")) return;
    const taskId = taskIdOf(String(metadata.langgraph_checkpoint_ns));
    if (runName === metadata.langgraph_node && !this.runByTask.has(taskId)) {
      this.taskByRun.set(runId, taskId);
      this.runByTask.set(taskId, runId);
      const toolCallId = toolCallIdOf(inputs);
      if (toolCallId) this.toolCallIds.set(taskId, toolCallId);
    }
    const ns = subgraphNs(graphNamespace(metadata));
    const trigger = taskIdOf(ns.at(-1));
    if (!trigger || this.open.has(trigger)) return;
    this.open.set(trigger, ns);
    this.push(ns, { event: "started" }, this.toolCallIds.get(trigger));
  }

  handleChainEnd(_outputs: unknown, runId: string) {
    this.end(runId, { event: "completed" });
  }

  handleChainError(error: unknown, runId: string) {
    const thrown = error ?? undefined;
    if (isParentCommand(thrown)) {
      this.end(runId, { event: "completed" });
    } else if (isGraphBubbleUp(thrown)) {
      this.end(runId, { event: "interrupted" });
    } else {
      this.end(runId, { event: "failed", error: HIDDEN_ERROR });
    }
  }

  private end(runId: string, outcome: Record<string, unknown>) {
    const taskId = this.taskByRun.get(runId);
    if (taskId == null) return;
    this.taskByRun.delete(runId);
    this.runByTask.delete(taskId);
    const toolCallId = this.toolCallIds.get(taskId);
    this.toolCallIds.delete(taskId);
    const child = this.open.get(taskId);
    if (child == null) return;
    this.open.delete(taskId);
    this.push(child, outcome, toolCallId);
  }

  private push(
    ns: string[],
    data: Record<string, unknown>,
    toolCallId: string | undefined,
  ) {
    this.events.push({
      event: "lifecycle",
      data: {
        ...data,
        ...(toolCallId ? { tool_call_id: toolCallId } : {}),
        namespace: ns,
      },
    });
  }
}
