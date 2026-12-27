"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useStream, useSubmissionQueue } from "@langchain/react";
import { type Assistant } from "@langchain/langgraph-sdk";
import { BaseMessage, HumanMessage } from "@langchain/core/messages";
import { v7 as uuidv7 } from "@langchain/core/utils/uuid";
import { A2UI_REPLY_KEY, type A2uiReply } from "@/app/lib/a2ui";
import type { Source, TodoItem, ToolApprovalInterruptData } from "@/app/types/types";
import { useClient } from "@/providers/ClientProvider";
import { useQueryState } from "nuqs";
import {
  fetchAgentFiles,
  getAgentFileSources,
  resolveStoreLocation,
  writeAgentFile,
  type AgentFile,
} from "@/app/lib/agentFiles";
import { settledStatus, stopBackgroundTask, type BackgroundTasks } from "@/app/lib/backgroundTasks";
import { requestSteer } from "@/app/lib/steering";
import { deleteAgentFile } from "@/app/lib/uploadFiles";
import { getConfig, isModelOverrideEnabled } from "@/lib/config";
import { useSubagentRuns } from "@/app/hooks/useSubagentRuns";
import { quotaRefusalMessage } from "@/app/hooks/useUsage";
import { extractStringFromMessageContent } from "@/app/utils/utils";
import { toast } from "sonner";
import { mutate as mutateGlobal } from "swr";

function stateFileSignature(value: unknown): string {
  if (typeof value === "string") return `s:${value.length}:${value.slice(0, 64)}`;
  if (value && typeof value === "object" && "content" in (value as object)) {
    const inner = (value as { content: unknown }).content;
    if (typeof inner === "string") return `o:${inner.length}:${inner.slice(0, 64)}`;
    if (Array.isArray(inner)) return `a:${inner.length}`;
  }
  return `x:${String(value ?? "").length}`;
}

export type StateType = {
  messages: BaseMessage[];
  todos: TodoItem[];
  files: Record<string, string>;
  /** Subagents the main agent started in the background, by the id of their thread. */
  async_tasks?: BackgroundTasks;
  email?: {
    id?: string;
    subject?: string;
    page_content?: string;
  };
};

/** Graph steps a run may take. One turn of the agent (model, tools, hooks) is five. */
const RECURSION_LIMIT = 125;

/** A message sent while the agent was working, waiting for its turn. */
export interface QueuedMessage {
  id: string;
  text: string;
  /** The user asked to send it now: the agent reads it after its current step. */
  isSteering: boolean;
}

export function useChat({
  activeAssistant,
  onHistoryRevalidate,
}: {
  activeAssistant: Assistant | null;
  onHistoryRevalidate?: () => void;
}) {
  const [threadId, setThreadId] = useQueryState("threadId");
  const client = useClient();
  const [shownThreadId, setShownThreadId] = useState(threadId);
  const [engineEpoch, setEngineEpoch] = useState(0);

  // Composer input state, lifted out of ChatInterface so any surface (paperclip,
  // Workspace > Files Upload, future drag-drop) can append a note in one place.
  const [input, setInput] = useState("");
  const [focusComposerNonce, setFocusComposerNonce] = useState(0);

  // The stream runtime handles reattach-to-in-flight-runs and thread
  // hydration automatically (no reconnectOnMount / fetchStateHistory), and
  // its root projections are root-namespace-only, so subagent output never
  // bleeds into `messages` (no filterSubagentMessages). Subagent progress
  // is exposed via `stream.subagents` + the scoped selector hooks.
  const stream = useStream<StateType, ToolApprovalInterruptData>({
    assistantId: activeAssistant?.assistant_id || "",
    client: client ?? undefined,
    // Never sent (`client` carries its own headers), but a change recreates
    // the stream engine. See `engineEpoch` below.
    defaultHeaders: { "x-engine-epoch": String(engineEpoch) },
    // Until the assistant resolves, assistantId is "". Hold the thread back;
    // the assistantId change recreates the stream engine, which then loads
    // this thread.
    threadId: activeAssistant ? (threadId ?? null) : null,
    onThreadId: setThreadId,
    // Thread-list freshness: run accepted + run ended (any terminal reason,
    // including errors and interrupts).
    onCreated: () => onHistoryRevalidate?.(),
    onCompleted: () => onHistoryRevalidate?.(),
  });
  // A message sent during a run becomes a pending run on the server, which
  // starts it once the current one ends.
  const queue = useSubmissionQueue(stream);

  // An engine that switches threads cancels the messages it queued on the one
  // it leaves. Opening the next thread in a new engine keeps them queued.
  if (threadId !== shownThreadId) {
    setShownThreadId(threadId);
    if (shownThreadId !== null && queue.size > 0) setEngineEpoch(engineEpoch + 1);
  }

  // Ids of the messages the user asked to send now.
  const [steeredIds, setSteeredIds] = useState<ReadonlySet<string>>(new Set());
  const requestedRunsRef = useRef(new Set<string>());

  // Split the queue into what still waits and what the active run already took:
  // a taken message shows in the conversation, but the SDK keeps listing it.
  const { queuedMessages, takenRunIds } = useMemo(() => {
    const shownIds = new Set(stream.messages.map(({ id }) => id));
    const waiting: (QueuedMessage & { messageId?: string })[] = [];
    const taken: string[] = [];
    for (const { id, values } of queue.entries) {
      const message = values?.messages?.at(-1);
      // Answers to an interrupt can queue too; those carry no message.
      if (!message) continue;
      if (message.id && shownIds.has(message.id)) {
        taken.push(id);
        continue;
      }
      waiting.push({
        id,
        messageId: message.id,
        text: extractStringFromMessageContent(message),
        isSteering: message.id != null && steeredIds.has(message.id),
      });
    }
    return { queuedMessages: waiting, takenRunIds: taken };
  }, [queue, stream.messages, steeredIds]);

  useEffect(() => {
    // Its run was cancelled when it was taken, so this only drops the entry.
    for (const id of takenRunIds) queue.cancel(id).catch(() => {});
  }, [queue, takenRunIds]);

  useEffect(() => {
    if (!threadId) return;
    for (const { id, messageId, isSteering } of queuedMessages) {
      if (!isSteering || requestedRunsRef.current.has(id)) continue;
      requestedRunsRef.current.add(id);
      requestSteer(client, threadId, id).catch(() => {
        requestedRunsRef.current.delete(id);
        setSteeredIds((ids) => new Set([...ids].filter((steered) => steered !== messageId)));
        toast.error("Couldn't send your message now. It's still queued.");
      });
    }
  }, [client, threadId, queuedMessages]);

  const { subagentRuns, stopTiming } = useSubagentRuns(
    stream.subagents,
    stream.isThreadLoading,
    stream.messages
  );

  // Web sources of background subagents, by the id of their thread. Their cards
  // report them, because only the cards read those threads.
  const [backgroundSources, setBackgroundSources] = useState<ReadonlyMap<string, Source[]>>(
    new Map()
  );
  const reportBackgroundSources = useCallback((taskId: string, sources: Source[]) => {
    setBackgroundSources((prev) => new Map(prev).set(taskId, sources));
  }, []);
  const backgroundTasks = stream.values.async_tasks;

  // Build the `config` arg for every `stream.submit`. Merges:
  //   - assistant-level config (from the LangGraph API)
  //   - per-invocation user model overrides from Settings (configurable.*)
  //   - any caller-supplied overrides (e.g. recursion_limit)
  // The middleware in backend/agents/career_agent/middleware.py reads
  // `configurable.main_agent_model` / `configurable.subagent_model`.
  // Unless the deployment pins its models, both keys are always sent: the
  // server merges `configurable` key by key over the thread's last run, so
  // omitting a blank one would keep that run's override. `null` means "no
  // override, use the default model".
  const buildSubmitConfig = useCallback(
    (extra?: Record<string, unknown>) => {
      const assistantConfig = (activeAssistant?.config ?? {}) as Record<string, unknown>;
      const assistantConfigurable = (assistantConfig.configurable ?? {}) as Record<string, unknown>;
      const userConfig = getConfig();
      const modelOverrides: Record<string, unknown> = {};
      if (isModelOverrideEnabled()) {
        modelOverrides.main_agent_model =
          userConfig?.mainAgentModel || (assistantConfigurable.main_agent_model ?? null);
        modelOverrides.subagent_model =
          userConfig?.subagentModel || (assistantConfigurable.subagent_model ?? null);
      }

      return {
        ...assistantConfig,
        ...(extra ?? {}),
        configurable: {
          ...assistantConfigurable,
          ...modelOverrides,
        },
      };
    },
    [activeAssistant?.config]
  );

  const sendMessage = useCallback(
    (content: string, options?: { a2uiReply?: A2uiReply; sendNow?: boolean }) => {
      // During a run the message waits in the server's queue.
      const isQueued = stream.isLoading;
      // A new message starts a new turn (resuming an interrupt doesn't).
      if (!isQueued) stopTiming();
      const id = uuidv7();
      if (isQueued && options?.sendNow) setSteeredIds((ids) => new Set([...ids, id]));
      // Optimistic echo is built in: the message renders immediately with its
      // client-minted id, which the server echo reconciles against.
      void stream.submit(
        {
          messages: [
            new HumanMessage({
              id,
              content,
              // Answers sent from an A2UI card keep the card's data model,
              // which the card replays when the thread is reopened.
              additional_kwargs: options?.a2uiReply ? { [A2UI_REPLY_KEY]: options.a2uiReply } : {},
            }),
          ],
        },
        {
          config: buildSubmitConfig({ recursion_limit: RECURSION_LIMIT }),
          // `submit` resolves even when the run is refused; errors only
          // arrive here.
          onError: (error) => {
            // Usage quota refusal (shared deployments only): say why and when,
            // and refresh the composer's quota state so it locks.
            const quotaMessage = quotaRefusalMessage(error);
            if (isQueued) {
              // Nothing in the chat shows a message that never got queued.
              setInput((draft) => draft || content);
              if (!quotaMessage) toast.error("Couldn't queue your message. Try again.");
            }
            if (!quotaMessage) return;
            toast.error(quotaMessage);
            void mutateGlobal((key) => Array.isArray(key) && key[1] === "usage");
          },
        }
      );
      // Update thread list immediately when sending a message
      onHistoryRevalidate?.();
    },
    [stream, buildSubmitConfig, onHistoryRevalidate, stopTiming]
  );

  const graphId = activeAssistant?.graph_id ?? null;
  const hasExternalSources = useMemo(() => Boolean(getAgentFileSources(graphId)), [graphId]);

  // Files surfaced to the UI: state files + (per-agent) store + disk files.
  const [extendedFiles, setExtendedFiles] = useState<AgentFile[]>([]);
  // True once refreshFiles has run with a resolved graphId — i.e. a fetch that
  // could actually see artifact uploads. First-run guidance (hero upload CTA,
  // pulse cue) gates on this so returning users get no first-paint flash.
  const [filesReady, setFilesReady] = useState(false);
  const extendedFilesRef = useRef<AgentFile[]>([]);
  extendedFilesRef.current = extendedFiles;

  // State-source files have no per-key timestamp on the backend. We stamp
  // them client-side on first appearance and on content change so they sort
  // alongside store/disk files. The map persists for the lifetime of the
  // hook (one session); on hard reload, all current state files get the
  // same "now" stamp at mount, then later edits float to the top.
  const stateStampsRef = useRef(new Map<string, { sig: string; at: number }>());

  const stateFilesRaw = stream.values.files ?? {};
  // Stable signature so the effect doesn't refire on every stream tick.
  const stateFilesSig = useMemo(() => JSON.stringify(stateFilesRaw), [stateFilesRaw]);

  const refreshFiles = useCallback(async () => {
    const stateFiles = JSON.parse(stateFilesSig) as Record<string, unknown>;

    const stamps = stateStampsRef.current;
    const seen = new Set<string>();
    const now = Date.now();
    let i = 0;
    for (const [path, value] of Object.entries(stateFiles)) {
      seen.add(path);
      const sig = stateFileSignature(value);
      const prev = stamps.get(path);
      if (!prev || prev.sig !== sig) {
        stamps.set(path, { sig, at: now + i });
      }
      i += 1;
    }
    for (const path of stamps.keys()) {
      if (!seen.has(path)) stamps.delete(path);
    }

    try {
      const files = await fetchAgentFiles({ client, graphId, stateFiles });
      const stamped = files.map((f) => {
        if (f.source !== "state") return f;
        const stamp = stamps.get(f.path)?.at;
        return stamp != null ? { ...f, modifiedAt: stamp } : f;
      });
      stamped.sort((a, b) => {
        const am = a.modifiedAt ?? -Infinity;
        const bm = b.modifiedAt ?? -Infinity;
        if (am !== bm) return bm - am;
        return a.path.localeCompare(b.path);
      });
      setExtendedFiles(stamped);
    } catch (e) {
      console.warn("fetchAgentFiles failed", e);
    }
    // Flip on failure too: the Files panel then shows the same (empty) picture,
    // so the first-run guidance stays consistent with it.
    if (graphId) setFilesReady(true);
  }, [client, graphId, stateFilesSig]);

  useEffect(() => {
    refreshFiles().catch(() => {});
    // Refetch on stream completion (isLoading transitions to false) so
    // store/disk writes from the latest run show up.
  }, [refreshFiles, stream.isLoading]);

  const filesMap = useMemo(() => {
    // extendedFiles is already DESC-sorted by modifiedAt; preserving insertion
    // order in a string-keyed object keeps that order for downstream consumers
    // (file paths start with "/" so they're not numeric-string keys).
    const out: Record<string, string> = {};
    for (const f of extendedFiles) out[f.path] = f.content;
    return out;
  }, [extendedFiles]);

  const setFiles = useCallback(
    async (files: Record<string, string>) => {
      // Diff against current to find which paths changed; route each by source.
      const current = extendedFilesRef.current;
      const currentMap = new Map(current.map((f) => [f.path, f]));

      // No external sources configured: preserve original full-state-update behavior.
      if (!hasExternalSources) {
        if (!threadId) return;
        await client.threads.updateState(threadId, { values: { files } });
        return;
      }

      const writes: Promise<void>[] = [];
      const stateFilesNext: Record<string, string> = {};
      let stateChanged = false;
      for (const [path, content] of Object.entries(files)) {
        const existing = currentMap.get(path);
        if (existing && existing.source === "state") {
          stateFilesNext[path] = content;
          if (existing.content !== content) stateChanged = true;
        } else if (existing && existing.content !== content) {
          writes.push(
            writeAgentFile({
              client,
              threadId,
              graphId,
              file: { ...existing, content },
            })
          );
        } else if (!existing) {
          // New file: route by virtual path prefix.
          const cfg = getAgentFileSources(graphId);
          let synthesized: AgentFile | null = null;
          if (cfg?.store && resolveStoreLocation(cfg.store, path)) {
            synthesized = {
              path,
              content,
              encoding: "utf-8",
              source: "store",
              sourceKey: path,
            };
          } else if (cfg?.artifacts) {
            const top = path.split("/")[1];
            if (top && cfg.artifacts.pathPrefixes.includes(`/${top}/`)) {
              synthesized = {
                path,
                content,
                encoding: "utf-8",
                source: "artifact",
                sourceKey: path,
              };
            }
          }
          if (synthesized) {
            writes.push(
              writeAgentFile({
                client,
                threadId,
                graphId,
                file: synthesized,
              })
            );
          } else {
            // Fallback: treat as state file.
            stateFilesNext[path] = content;
            stateChanged = true;
          }
        } else {
          // existing && unchanged: keep state files in the next map for state writes.
          if (existing.source === "state") stateFilesNext[path] = content;
        }
      }
      if (stateChanged && threadId) {
        writes.push(
          client.threads
            .updateState(threadId, { values: { files: stateFilesNext } })
            .then(() => undefined)
        );
      }
      await Promise.all(writes);
      // Refetch to pick up new modified_at, etc.
      const stateFiles = (stream.values.files ?? {}) as Record<string, unknown>;
      const refreshed = await fetchAgentFiles({
        client,
        graphId,
        stateFiles,
      });
      setExtendedFiles(refreshed);
    },
    [client, threadId, graphId, hasExternalSources, stream.values.files]
  );

  const removeFile = useCallback(
    async (virtualPath: string) => {
      const file = extendedFilesRef.current.find((f) => f.path === virtualPath);
      if (!file) throw new Error(`File not found: ${virtualPath}`);
      if (file.source !== "artifact") {
        throw new Error("Only artifact files can be deleted from the UI");
      }
      await deleteAgentFile(file.sourceKey);
      await refreshFiles();
    },
    [refreshFiles]
  );

  const removeFiles = useCallback(
    async (
      virtualPaths: string[]
    ): Promise<{ deleted: string[]; errors: { path: string; reason: string }[] }> => {
      const results = await Promise.allSettled(
        virtualPaths.map(async (vp) => {
          const file = extendedFilesRef.current.find((f) => f.path === vp);
          if (!file) throw new Error(`File not found: ${vp}`);
          if (file.source !== "artifact") {
            throw new Error("Only artifact files can be deleted from the UI");
          }
          await deleteAgentFile(file.sourceKey);
          return vp;
        })
      );
      const deleted: string[] = [];
      const errors: { path: string; reason: string }[] = [];
      results.forEach((r, i) => {
        if (r.status === "fulfilled") {
          deleted.push(r.value);
        } else {
          const reason =
            r.reason instanceof Error ? r.reason.message : String(r.reason ?? "Delete failed");
          errors.push({ path: virtualPaths[i], reason });
        }
      });
      await refreshFiles();
      return { deleted, errors };
    },
    [refreshFiles]
  );

  const appendUploadNote = useCallback((filenames: string[]) => {
    if (filenames.length === 0) return;
    const note = `Uploaded: ${filenames.join(", ")}\n`;
    setInput((prev) => (prev.trim() ? `${prev.replace(/\n+$/, "")}\n\n${note}` : note));
    setFocusComposerNonce((n) => n + 1);
  }, []);

  const resumeInterrupt = useCallback(
    (value: unknown, target?: { interruptId?: string; namespace?: string[] }) => {
      // With an explicit target this resumes that exact interrupt (required
      // when several are pending, e.g. parallel subagents; `namespace`
      // addresses subgraph interrupts). Without one, respond() falls back to
      // the newest unresolved interrupt on the thread.
      void stream.respond(value, {
        config: buildSubmitConfig(),
        ...(target?.interruptId ? { interruptId: target.interruptId } : {}),
        ...(target?.namespace ? { namespace: target.namespace } : {}),
      });
      // Update thread list when resuming from interrupt
      onHistoryRevalidate?.();
    },
    [stream, buildSubmitConfig, onHistoryRevalidate]
  );

  // Stops everything: queued messages go back to the composer. They have to
  // leave the queue first, or the server starts the next one as the run ends.
  // Subagents in the background are part of what the user asked for, so they stop too.
  const stopStream = useCallback(() => {
    for (const task of Object.values(backgroundTasks ?? {})) {
      if (settledStatus(task)) continue;
      stopBackgroundTask(client, task.task_id).catch(() =>
        toast.error(`Couldn't stop ${task.agent_name}. Stop it from its card.`)
      );
    }
    if (queue.size === 0) {
      void stream.stop();
      return;
    }
    const texts = queuedMessages.map(({ text }) => text);
    setInput((draft) => [...texts, draft].filter((text) => text.trim()).join("\n\n"));
    void queue
      .clear()
      .catch(() => {})
      .then(() => stream.stop());
  }, [client, stream, queue, queuedMessages, backgroundTasks]);

  // The agent reads these after its current step, in the run already going.
  // Earlier messages go along, so the order they were sent in holds.
  const sendQueuedNow = useCallback(
    (id?: string) => {
      const last = id ? queuedMessages.findIndex((message) => message.id === id) : undefined;
      if (last === -1) return;
      const now = queuedMessages.slice(0, last === undefined ? undefined : last + 1);
      setSteeredIds((ids) => new Set([...ids, ...now.flatMap(({ messageId }) => messageId ?? [])]));
    },
    [queuedMessages]
  );

  // For when the current step takes too long to wait for. Ends only the current
  // run, keeping the steps it finished, so the server starts the next queued
  // message. Submitting it again with `multitaskStrategy: "interrupt"` would
  // cancel the rest of the queue too.
  const interruptForQueued = useCallback(() => {
    void stream.stop();
  }, [stream]);

  const removeQueued = useCallback(
    (id: string) => {
      queue.cancel(id).catch(() => toast.error("Couldn't remove the queued message."));
    },
    [queue]
  );

  return {
    stream,
    todos: stream.values.todos ?? [],
    files: filesMap,
    email: stream.values.email,
    setFiles,
    refreshFiles,
    filesReady,
    removeFile,
    removeFiles,
    input,
    setInput,
    appendUploadNote,
    focusComposerNonce,
    messages: stream.messages,
    isLoading: stream.isLoading,
    isThreadLoading: stream.isThreadLoading,
    interrupt: stream.interrupt,
    // Every interrupt waiting on the thread, subagents' included.
    interrupts: stream.interrupts,
    sendMessage,
    stopStream,
    queuedMessages,
    sendQueuedNow,
    interruptForQueued,
    removeQueued,
    resumeInterrupt,
    // Subagent discovery map, keyed by the `task` tool-call id that spawned
    // each subagent. Content (nested tool calls) is fetched lazily via the
    // scoped selector hooks (`useToolCalls(stream, snapshot)`).
    subagents: stream.subagents,
    // Durations for those subagents — never read them off the snapshots.
    subagentRuns,
    // Same for the ones on threads of their own.
    backgroundTasks,
    backgroundSources,
    reportBackgroundSources,
  };
}
