"use client";

import { useCallback, useState } from "react";
import type { SubagentDiscoverySnapshot } from "@langchain/react";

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
}

const INITIAL_STATE: SubagentRunsState = { runs: new Map(), wasThreadLoading: false };

function observeRun(
  run: SubagentRun | undefined,
  snapshot: SubagentDiscoverySnapshot,
  isRestoring: boolean
): SubagentRun {
  // `startedAt` is fixed per discovery, so a new one means the thread was
  // reopened and this subagent reseeded.
  if (!run || run.startedAt.getTime() !== snapshot.startedAt.getTime()) {
    return {
      startedAt: snapshot.startedAt,
      completedAt: null,
      isTiming: !isRestoring && snapshot.status === "running",
    };
  }
  if (!run.isTiming || snapshot.status === "running") return run;
  return { ...run, completedAt: snapshot.completedAt, isTiming: false };
}

/** Returns `state` itself when nothing changed. */
function observe(
  state: SubagentRunsState,
  subagents: SubagentSnapshots,
  isThreadLoading: boolean
): SubagentRunsState {
  // Hydration seeds subagents and clears `isThreadLoading` together, so the
  // first render after loading is the one that sees what it restored.
  const isRestoring = isThreadLoading || state.wasThreadLoading;
  const runs = new Map<string, SubagentRun>();
  let changed = state.runs.size !== subagents.size;
  for (const [id, snapshot] of subagents) {
    const prev = state.runs.get(id);
    const next = observeRun(prev, snapshot, isRestoring);
    if (next !== prev) changed = true;
    runs.set(id, next);
  }
  if (!changed && state.wasThreadLoading === isThreadLoading) return state;
  return { runs: changed ? runs : state.runs, wasThreadLoading: isThreadLoading };
}

/**
 * Times the subagents this page watched run, keyed like `stream.subagents`.
 *
 * Snapshot timestamps can't be shown as they are. The SDK stamps both when it
 * processes an event, not when the event happened: hydrating a thread gives
 * every old subagent a fresh `startedAt`, and any later `values` event (or
 * replayed `tool-finished`) that covers a finished one moves its `completedAt`
 * to now. So only a subagent first seen running, outside hydration, is timed,
 * and its first end time is kept.
 *
 * Call `stopTiming` before starting a new turn. Subagents the last turn left
 * unfinished (a stopped run) can't finish any more, but the backend answers
 * their dangling `task` calls in the new turn and the SDK takes that for
 * completion. Resuming an interrupt continues the same turn: don't call it.
 */
export function useSubagentRuns(
  subagents: SubagentSnapshots,
  isThreadLoading: boolean
): { subagentRuns: ReadonlyMap<string, SubagentRun>; stopTiming: () => void } {
  // Render-phase adjustment rather than an effect, so a card never paints a
  // time that the next frame takes back.
  const [state, setState] = useState(INITIAL_STATE);
  const observed = observe(state, subagents, isThreadLoading);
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
