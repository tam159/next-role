"use client";

import React, { useMemo } from "react";
import { BackgroundNotice } from "@/app/components/BackgroundNotice";
import { BackgroundSubagentCard } from "@/app/components/BackgroundSubagentCard";
import { QueuedSubagentCard, SubagentCard } from "@/app/components/SubagentCard";
import { ToolCallGroup } from "@/app/components/ToolCallGroup";
import { MarkdownContent } from "@/app/components/MarkdownContent";
import { LogoMark } from "@/app/components/LogoMark";
import type { Source, ToolCall } from "@/app/types/types";
import type { ApprovalsBundle } from "@/app/hooks/useInterruptApprovals";
import type { SubagentRun } from "@/app/hooks/useSubagentRuns";
import type { BaseMessage } from "@langchain/core/messages";
import type { AnyStream } from "@langchain/react";
import { ChartCard } from "@/app/components/charts/ChartCard";
import { CHART_TOOL_NAME } from "@/app/lib/charts";
import {
  START_BACKGROUND_TOOL_NAME,
  backgroundNotice,
  type BackgroundTasks,
} from "@/app/lib/backgroundTasks";
import { A2uiToolCard } from "@/app/components/a2ui/A2uiToolCard";
import { A2UI_TOOL_NAMES, type A2uiReply, type CardReply } from "@/app/lib/a2ui";
import { extractStringFromMessageContent } from "@/app/utils/utils";
import { cn } from "@/lib/utils";

interface ChatMessageProps {
  message: BaseMessage;
  toolCalls: ToolCall[];
  /**
   * The merged run of regular tool calls headed by this message (batched per
   * issuing message), or null when this message's calls render under an
   * earlier head. Computed in ChatInterface, where runs span messages.
   */
  toolBatches?: ToolCall[][] | null;
  isOpenEndedGroup?: boolean;
  isLoading?: boolean;
  showAvatar?: boolean;
  /** HITL approval state from useInterruptApprovals (owned by ChatInterface). */
  approvals?: ApprovalsBundle;
  stream: AnyStream;
  /** Subagent timing from useSubagentRuns (owned by useChat). */
  subagentRuns?: ReadonlyMap<string, SubagentRun>;
  /** Hands a background subagent's web sources to the Workspace panel. */
  onBackgroundSources?: (taskId: string, sources: Source[]) => void;
  /** The user message that followed this one — an A2UI card's answers. */
  cardReply?: CardReply;
  /** Whether an A2UI card in this message can still be answered. */
  canAnswerCard?: boolean;
  onCardReply?: (text: string, a2ui: A2uiReply) => void;
}

export const ChatMessage = React.memo<ChatMessageProps>(
  ({
    message,
    toolCalls,
    toolBatches,
    isOpenEndedGroup,
    isLoading,
    showAvatar = true,
    approvals,
    stream,
    subagentRuns,
    onBackgroundSources,
    cardReply,
    canAnswerCard = false,
    onCardReply,
  }) => {
    const isUser = message.type === "human";
    const messageContent = extractStringFromMessageContent(message);
    const hasContent = messageContent && messageContent.trim() !== "";
    const hasToolCalls = toolCalls.length > 0;

    // A `task` tool call's id doubles as the subagent discovery key:
    // `stream.subagents` is keyed by the spawning tool-call id.
    const taskToolCalls = useMemo(
      () =>
        toolCalls.filter(
          (toolCall) =>
            toolCall.name === "task" &&
            toolCall.args["subagent_type"] &&
            toolCall.args["subagent_type"] !== "" &&
            toolCall.args["subagent_type"] !== null
        ),
      [toolCalls]
    );

    const backgroundToolCalls = useMemo(
      () =>
        toolCalls.filter(
          (toolCall) =>
            toolCall.name === START_BACKGROUND_TOOL_NAME && Boolean(toolCall.args["subagent_type"])
        ),
      [toolCalls]
    );

    // Charts get their own card for the same reason subagents do: they are the
    // answer, not a step toward it, and the tool rail collapses when a run ends.
    const chartToolCalls = useMemo(
      () => toolCalls.filter((toolCall) => toolCall.name === CHART_TOOL_NAME),
      [toolCalls]
    );

    // An A2UI card is something to answer, so it sits in the message column
    // where the reply will follow it.
    const cardToolCalls = useMemo(
      () => toolCalls.filter((toolCall) => A2UI_TOOL_NAMES.has(toolCall.name)),
      [toolCalls]
    );

    const isThinking =
      !isUser && !hasContent && !hasToolCalls && taskToolCalls.length === 0 && isLoading;

    const notice = backgroundNotice(message);
    if (notice) return <BackgroundNotice {...notice} />;

    return (
      <div
        className={cn(
          "flex w-full max-w-full items-start overflow-x-hidden",
          isUser ? "flex-row-reverse" : "gap-3"
        )}
      >
        {!isUser &&
          (showAvatar ? (
            <LogoMark size={28} className="mt-4 shrink-0" />
          ) : (
            <div className="w-7 shrink-0" aria-hidden />
          ))}
        <div className={cn("min-w-0", isUser ? "max-w-[78%]" : "flex-1")}>
          {isThinking && (
            <div className="mt-4 flex items-center gap-2.5 text-sm text-secondary">
              <span className="flex gap-1">
                <span className="size-1.5 animate-pulse rounded-full bg-brand-accent [animation-duration:1s]" />
                <span className="size-1.5 animate-pulse rounded-full bg-brand-accent [animation-delay:0.2s] [animation-duration:1s]" />
                <span className="size-1.5 animate-pulse rounded-full bg-brand-accent [animation-delay:0.4s] [animation-duration:1s]" />
              </span>
              Working through your request
            </div>
          )}
          {hasContent && (
            <div className={cn("relative flex items-end gap-0")}>
              <div
                className={cn(
                  "mt-4 overflow-hidden text-[15px] leading-[1.6] font-normal wrap-break-word",
                  isUser
                    ? "rounded-2xl rounded-br-[5px] border border-primary/15 px-4 py-2.5 text-primary shadow-xs"
                    : "pt-1 text-primary"
                )}
                style={isUser ? { backgroundColor: "var(--color-user-message-bg)" } : undefined}
              >
                {isUser ? (
                  <p className="m-0 text-[15px] leading-relaxed wrap-break-word whitespace-pre-wrap">
                    {messageContent}
                  </p>
                ) : hasContent ? (
                  <MarkdownContent content={messageContent} />
                ) : null}
              </div>
            </div>
          )}
          {toolBatches && toolBatches.length > 0 && (
            <ToolCallGroup
              batches={toolBatches}
              isLoading={isLoading}
              isOpenEnded={isOpenEndedGroup}
              approvalByToolCallId={approvals?.approvalByToolCallId}
              queuedDecisions={approvals?.queuedDecisions}
              onDecide={approvals?.decide}
            />
          )}
          {!isUser && chartToolCalls.length > 0 && (
            <div className="mt-4 flex w-full flex-col gap-4">
              {chartToolCalls.map((toolCall) => (
                <ChartCard key={toolCall.id} toolCall={toolCall} />
              ))}
            </div>
          )}
          {!isUser && cardToolCalls.length > 0 && (
            <div className="mt-4 flex w-full flex-col gap-4">
              {cardToolCalls.map((toolCall) => (
                <A2uiToolCard
                  key={toolCall.id}
                  toolCall={toolCall}
                  reply={cardReply}
                  canAnswer={canAnswerCard}
                  onReply={onCardReply}
                />
              ))}
            </div>
          )}
          {!isUser && taskToolCalls.length > 0 && (
            <div className="mt-4 flex w-full flex-col gap-4">
              {taskToolCalls.map((toolCall) => {
                const snapshot = stream.subagents.get(toolCall.id);
                if (!snapshot) {
                  // Discovery hasn't landed yet (the task call's args are
                  // still streaming): show a header-only queued card until
                  // the tools-channel event creates the snapshot.
                  return (
                    <QueuedSubagentCard
                      key={toolCall.id}
                      name={String(toolCall.args["subagent_type"])}
                    />
                  );
                }
                return (
                  <SubagentCard
                    key={toolCall.id}
                    stream={stream}
                    snapshot={snapshot}
                    run={subagentRuns?.get(toolCall.id)}
                    taskToolCall={toolCall}
                    isLoading={isLoading}
                    approvals={approvals}
                  />
                );
              })}
            </div>
          )}
          {!isUser && backgroundToolCalls.length > 0 && (
            <div className="mt-4 flex w-full flex-col gap-4">
              {backgroundToolCalls.map((toolCall) => (
                <BackgroundSubagentCard
                  key={toolCall.id}
                  toolCall={toolCall}
                  tasks={(stream.values as { async_tasks?: BackgroundTasks }).async_tasks}
                  onSources={onBackgroundSources}
                />
              ))}
            </div>
          )}
        </div>
      </div>
    );
  }
);

ChatMessage.displayName = "ChatMessage";
