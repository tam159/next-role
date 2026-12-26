"use client";

import { useCallback, useMemo } from "react";
import dynamic from "next/dynamic";
import { AlertCircle, Loader2 } from "lucide-react";
import { MarkdownContent } from "@/app/components/MarkdownContent";
import {
  QUIZ_TOOL_NAME,
  parseA2uiResult,
  replyTextFor,
  withChoiceLabels,
  withReplyData,
  type A2uiAction,
  type A2uiReply,
  type CardReply,
} from "@/app/lib/a2ui";
import type { ToolCall } from "@/app/types/types";
import { cn } from "@/lib/utils";

const Skeleton = () => <div className="h-[168px] animate-pulse rounded-[14px] bg-surface3" />;

const A2uiSurfaceView = dynamic(
  () => import("@/app/components/a2ui/A2uiSurfaceView").then((module) => module.A2uiSurfaceView),
  { ssr: false, loading: Skeleton }
);

/** Card text is model-written Markdown, drawn the way chat replies are. */
const CardMarkdown = ({ markdown }: { markdown: string }) => <MarkdownContent content={markdown} />;

const COPY: Record<string, { label: string; pending: string }> = {
  [QUIZ_TOOL_NAME]: { label: "Practice question", pending: "Preparing a question…" },
};
const DEFAULT_COPY = { label: "Card from the agent", pending: "Preparing a card…" };

interface A2uiToolCardProps {
  toolCall: ToolCall;
  /** The user message that followed this card, once there is one. */
  reply?: CardReply;
  /** False once the card is answered, or while the composer is locked. */
  canAnswer: boolean;
  onReply?: (text: string, a2ui: A2uiReply) => void;
}

/**
 * A card a tool call drew with A2UI (`show_ui` or `present_quiz`).
 *
 * The tool's artifact is the card; this component only decides when it is
 * interactive and turns a button press into the user's next chat message.
 * Everything comes from the tool call and the message after it, never from
 * live stream events, so a reopened thread shows the card with the answers
 * that were sent.
 */
export function A2uiToolCard({ toolCall, reply, canAnswer, onReply }: A2uiToolCardProps) {
  const { name, artifact, result } = toolCall;
  const copy = COPY[name] ?? DEFAULT_COPY;

  const card = useMemo(
    () => parseA2uiResult(artifact) ?? parseA2uiResult(result),
    [artifact, result]
  );
  const messages = useMemo(() => card && withReplyData(card, reply?.a2ui), [card, reply]);

  const handleAction = useCallback(
    (action: A2uiAction) => {
      const text = replyTextFor(name, card ? withChoiceLabels(card, action) : action);
      if (text) onReply?.(text, { surfaceId: action.surfaceId, data: action.data });
    },
    [name, card, onReply]
  );

  if (!result) {
    return (
      <div className="flex items-center gap-2 text-sm text-tertiary">
        <Loader2 className="size-4 animate-spin" />
        {copy.pending}
      </div>
    );
  }

  if (!messages) {
    // The tools report failures as `Error: ...` prose whose detail is for the
    // agent, which reads it and usually tries again; the first line is enough.
    return (
      <div className="flex items-start gap-2 rounded-lg bg-surface3 px-3 py-2.5 text-[13px] text-secondary">
        <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" />
        <span>{String(result).split("\n")[0].slice(0, 200)}</span>
      </div>
    );
  }

  return (
    <section
      aria-label={copy.label}
      // `inert` takes the whole card out of focus and pointer handling, which
      // the catalog's components have no shared "read-only" switch for.
      inert={!canAnswer}
      className={cn("w-full transition-opacity", !canAnswer && "opacity-75")}
    >
      <A2uiSurfaceView messages={messages} onAction={handleAction} markdown={CardMarkdown} />
    </section>
  );
}
