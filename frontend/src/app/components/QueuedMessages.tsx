"use client";

import { Clock, CornerDownRight, Loader2, X } from "lucide-react";
import type { QueuedMessage } from "@/app/hooks/useChat";

interface QueuedMessagesProps {
  messages: QueuedMessage[];
  onSendNow: (id: string) => void;
  onInterrupt: () => void;
  onRemove: (id: string) => void;
}

const ACTION_CLASS =
  "flex shrink-0 items-center gap-1 rounded-lg px-2 py-1 text-xs font-medium transition-colors";

/**
 * Messages sent while the agent was working, oldest first. "Send now" lets the
 * agent finish its current step and then read the message. A step can take
 * minutes (a subagent), so the next message then offers to interrupt it.
 */
export function QueuedMessages({
  messages,
  onSendNow,
  onInterrupt,
  onRemove,
}: QueuedMessagesProps) {
  if (messages.length === 0) return null;
  const nextToSend = messages.findIndex(({ isSteering }) => !isSteering);
  return (
    <ul
      aria-label="Queued messages"
      className="m-0 mb-2 flex max-h-40 list-none flex-col divide-y divide-primary overflow-y-auto rounded-xl border border-primary bg-surface-raised p-0 shadow-sm"
    >
      {messages.map(({ id, text, isSteering }, index) => (
        <li key={id} className="m-0 flex items-center gap-2 py-1.5 pr-1.5 pl-3.5">
          {isSteering ? (
            <Loader2 size={13} aria-hidden className="shrink-0 animate-spin text-brand-accent" />
          ) : (
            <Clock size={13} aria-hidden className="shrink-0 text-tertiary" />
          )}
          <span className="min-w-0 flex-1">
            <span title={text} className="block truncate text-[13px] text-secondary">
              {text}
            </span>
            {isSteering && (
              <span className="block truncate text-[11.5px] text-tertiary">
                Sending after the current step
              </span>
            )}
          </span>
          {index === nextToSend && (
            <button
              type="button"
              onClick={() => onSendNow(id)}
              title="The agent finishes its current step, then reads this message"
              className={`${ACTION_CLASS} text-brand-accent hover:bg-brand-accent-soft`}
            >
              <CornerDownRight size={13} aria-hidden />
              Send now
            </button>
          )}
          {isSteering && index === 0 && (
            <button
              type="button"
              onClick={onInterrupt}
              title="Don't wait: cut the current step off and send this message"
              className={`${ACTION_CLASS} text-secondary hover:bg-surface3 hover:text-primary`}
            >
              Interrupt
            </button>
          )}
          <button
            type="button"
            onClick={() => onRemove(id)}
            aria-label="Remove queued message"
            title="Remove from queue"
            className="grid size-7 shrink-0 place-items-center rounded-full text-tertiary transition-colors hover:bg-surface3 hover:text-primary"
          >
            <X size={14} />
          </button>
        </li>
      ))}
    </ul>
  );
}
