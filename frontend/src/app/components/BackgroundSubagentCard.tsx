"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useStream } from "@langchain/react";
import { toast } from "sonner";
import useSWR from "swr";
import { Button } from "@/components/ui/button";
import { QueuedSubagentCard, SubagentCardView } from "@/app/components/SubagentCard";
import {
  backgroundDuration,
  backgroundGraphId,
  finalAnswer,
  isStillWorking,
  liveStatus,
  settledStatus,
  startedTaskId,
  stopBackgroundTask,
  type BackgroundTask,
  type BackgroundTasks,
} from "@/app/lib/backgroundTasks";
import type { Source, SubAgent, ToolCall } from "@/app/types/types";
import { extractSourcesFromToolCalls } from "@/app/utils/sources";
import { useClient } from "@/providers/ClientProvider";

/** How long after its stream ends a card asks the server whether work goes on. */
const RECHECK_MS = 500;

interface BackgroundSubagentCardProps {
  toolCall: ToolCall;
  tasks?: BackgroundTasks;
  /** Hands the web sources it found to the Workspace panel. */
  onSources?: (taskId: string, sources: Source[]) => void;
}

/**
 * The card of a subagent that runs in the background, on a thread of its own.
 *
 * The chat's stream carries nothing of its work, so the card opens a stream on
 * that thread. It follows the thread only until the main agent knows how the
 * task ended, because each followed thread holds a connection open and browsers
 * allow six to one HTTP/1.1 host. The key replaces the stream at that point.
 */
export function BackgroundSubagentCard({
  toolCall,
  tasks,
  onSources,
}: BackgroundSubagentCardProps) {
  const name = String(toolCall.args["subagent_type"] ?? "");
  const taskId = startedTaskId(toolCall.result);
  if (!taskId) {
    return <QueuedSubagentCard name={name} status={toolCall.result ? "error" : "pending"} />;
  }
  const task = tasks?.[taskId];
  return (
    <TaskThreadCard
      key={settledStatus(task) ? "settled" : "live"}
      taskId={taskId}
      name={name}
      task={task}
      toolCall={toolCall}
      onSources={onSources}
    />
  );
}

function TaskThreadCard({
  taskId,
  name,
  task,
  toolCall,
  onSources,
}: {
  taskId: string;
  name: string;
  task?: BackgroundTask;
  toolCall: ToolCall;
  onSources?: (taskId: string, sources: Source[]) => void;
}) {
  const client = useClient();
  const settled = settledStatus(task);
  const [stopping, setStopping] = useState(false);
  const stream = useStream({
    client,
    assistantId: backgroundGraphId(name),
    threadId: taskId,
    watchThread: !settled,
  });
  const { toolCalls, messages, isLoading, hydrate } = stream;

  // New instructions from the main agent replace the subagent's run. The SDK stops
  // following the old run, then starts to listen for new ones, and misses one that
  // began in between. So a stream that ended doesn't mean the work did: ask, and
  // load the thread again to join a run that was missed.
  const [isConfirmedIdle, setIsConfirmedIdle] = useState(false);
  useEffect(() => {
    if (settled || isLoading) return;
    let isStale = false;
    const timer = setTimeout(() => {
      isStillWorking(client, taskId)
        .catch(() => false)
        .then((isWorking) => {
          if (isStale) return;
          if (isWorking) void hydrate(taskId);
          else setIsConfirmedIdle(true);
        });
    }, RECHECK_MS);
    return () => {
      isStale = true;
      clearTimeout(timer);
      setIsConfirmedIdle(false);
    };
  }, [client, taskId, settled, isLoading, hydrate]);

  const sources = useMemo(() => extractSourcesFromToolCalls(toolCalls), [toolCalls]);
  useEffect(() => {
    // Empty while the thread loads, also when it is opened again as it settles.
    if (sources.length > 0) onSources?.(taskId, sources);
  }, [onSources, taskId, sources]);

  const live = liveStatus(stream);
  const status = settled ?? (live === "incomplete" && !isConfirmedIdle ? "active" : live);
  const isRunning = status === "active" || status === "pending";
  // The thread can show the answer a moment before the server records the end of
  // the run, so ask again until it has.
  const hasEnded = status === "completed" || status === "error";
  const { data: durationLabel } = useSWR(
    hasEnded ? ["background-duration", taskId] : null,
    () => backgroundDuration(client, taskId),
    { refreshInterval: (latest) => (latest === undefined ? 1000 : 0), dedupingInterval: 500 }
  );
  const output = settled === "error" ? undefined : finalAnswer(messages);
  const subAgent: SubAgent = useMemo(
    () => ({
      id: toolCall.id,
      name: toolCall.name,
      subAgentName: name,
      input: toolCall.args,
      output: output ? { result: output } : undefined,
      status,
    }),
    [toolCall, name, output, status]
  );

  const stop = useCallback(() => {
    setStopping(true);
    stopBackgroundTask(client, taskId)
      .catch(() => toast.error(`Couldn't stop ${name}. Try again.`))
      .finally(() => setStopping(false));
  }, [client, taskId, name]);

  return (
    <SubagentCardView
      subAgent={subAgent}
      toolCalls={toolCalls}
      messages={messages}
      isRunning={status === "active"}
      durationLabel={hasEnded ? durationLabel : null}
      note={isRunning ? "in the background" : undefined}
      action={
        isRunning ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={stopping}
            onClick={stop}
            aria-label={`Stop ${name}`}
          >
            Stop
          </Button>
        ) : undefined
      }
    />
  );
}
