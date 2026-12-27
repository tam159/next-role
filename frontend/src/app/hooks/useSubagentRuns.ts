"use client";

import { useCallback, useState } from "react";
import type { SubagentDiscoverySnapshot } from "@langchain/react";
import { isAIMessage, type BaseMessage } from "@langchain/core/messages";

type SubagentSnapshots = ReadonlyMap<string, SubagentDiscoverySnapshot>;

/** One discovered subagent, and how long it took if this page watched it run. */
export interface SubagentRun {
  startedAt: Date;
  /** When the page saw the run end; null while it runs or if it wasn't watched. */
  completedAt: Date | null;
  /** Whether a later snapshot may still end this run. */
  isTiming: boolean;
}

interface SubagentRunsState {
  runs: ReadonlyMap<string, SubagentRun>;
  wasThreadLoading: boolean;
  /** Tool calls the thread already held when it loaded. */
  loadedCallIds: ReadonlySet<string>;
}

const INITIAL_STATE: SubagentRunsState = {
  runs: new Map(),
  wasThreadLoading: false,
  loadedCallIds: new Set(),
};

function toolCallIds(messages: BaseMessage[]): ReadonlySet<string> {
  return new Set(
    messages.flatMap((message) =>
      isAIMessage(message) ? (message.tool_calls ?? []).flatMap(({ id }) => id ?? []) : []
    )
  );
}

function observeRun(
  run: SubagentRun | undefined,
  snapshot: SubagentDiscoverySnapshot,
  isRestoring: boolean
): SubagentRun {
  const isRestamped = run?.startedAt.getTime() !== snapshot.startedAt.getTime();
  if (!run || (isRestamped && isRestoring)) {
    return {
      startedAt: snapshot.startedAt,
      completedAt: null,
      isTiming: !isRestoring && snapshot.status === "running",
    };
  }
  if (!run.isTiming) return run;
  // No end yet: running, or "incomplete" (paused for an approval, or stopped).
  // A pause resumes the same run; a stopped one is closed out by `stopTiming`
  // when the next turn starts.
  if (!snapshot.completedAt) {
    return isRestamped ? { ...run, startedAt: snapshot.startedAt } : run;
  }
  return { ...run, completedAt: snapshot.completedAt, isTiming: false };
}

/** Returns `state` itself when nothing changed. */
function observe(
  state: SubagentRunsState,
  subagents: SubagentSnapshots,
  isThreadLoading: boolean,
  messages: BaseMessage[]
): SubagentRunsState {
  const isRestoring = isThreadLoading || state.wasThreadLoading;
  // A thread loaded mid-run lists its running subagents only once the page has
  // joined the run, after loading. Their `task` calls came with the thread.
  const loadedCallIds =
    state.wasThreadLoading && !isThreadLoading ? toolCallIds(messages) : state.loadedCallIds;
  const runs = new Map<string, SubagentRun>();
  let changed = state.runs.size !== subagents.size;
  for (const [id, snapshot] of subagents) {
    const prev = state.runs.get(id);
    const next = observeRun(prev, snapshot, isRestoring || loadedCallIds.has(id));
    if (next !== prev) changed = true;
    runs.set(id, next);
  }
  if (!changed && state.wasThreadLoading === isThreadLoading) return state;
  return {
    runs: changed ? runs : state.runs,
    wasThreadLoading: isThreadLoading,
    loadedCallIds,
  };
}

/**
 * Times the subagents this page watched run, keyed like `stream.subagents`.
 *
 * Snapshot timestamps can't be shown as they are. The SDK stamps both when it
 * processes an event, not when the event happened: hydrating a thread gives
 * every old subagent a fresh `startedAt`, one restored mid-run gets another
 * with its first live event, and a repeated result moves `completedAt` to now.
 * So only a subagent the page saw start is timed, and its first end time is
 * kept.
 *
 * The server saves the real time with the result, and cards prefer that. This is
 * for chats from before it did.
 *
 * Call `stopTiming` before starting a new turn. Subagents the last turn left
 * unfinished (a stopped run) can't finish any more, but the backend answers
 * their dangling `task` calls in the new turn and the SDK takes that for
 * completion. Resuming an interrupt continues the same turn: don't call it.
 */
export function useSubagentRuns(
  subagents: SubagentSnapshots,
  isThreadLoading: boolean,
  messages: BaseMessage[]
): { subagentRuns: ReadonlyMap<string, SubagentRun>; stopTiming: () => void } {
  // Render-phase adjustment rather than an effect, so a card never paints a
  // time that the next frame takes back.
  const [state, setState] = useState(INITIAL_STATE);
  const observed = observe(state, subagents, isThreadLoading, messages);
  if (observed !== state) setState(observed);

  const stopTiming = useCallback(() => {
    setState((prev) => ({
      ...prev,
      runs: new Map(
        Array.from(prev.runs, ([id, run]) => [id, run.isTiming ? { ...run, isTiming: false } : run])
      ),
    }));
  }, []);

  return { subagentRuns: observed.runs, stopTiming };
}
