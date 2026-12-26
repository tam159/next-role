import { z } from "zod";

/**
 * A2UI cards the career agent shows in the conversation.
 *
 * A2UI is a declarative UI protocol: the agent sends JSON messages describing
 * a surface (components plus a data model) and the client draws it with its
 * own components. Two tools produce them, at the two ends of A2UI's range:
 *
 * - `show_ui` — the agent composes the card itself from the catalog, so an
 *   intake form or a tailoring checklist fits what this conversation needs.
 * - `present_quiz` — a fixed layout in code; the agent sends only data.
 *
 * Both return the A2UI messages as the tool message's `artifact`, so a card
 * rebuilds from message history like any other tool call and a reopened thread
 * shows it again. Pressing a button sends an ordinary chat message (readable
 * by the agent and the user) that carries the card's final data model in
 * `additional_kwargs`, so a reopened thread can show what was answered.
 *
 * Mirrors `backend/agents/career_agent/a2ui.py` and `quiz.py`.
 */
export const A2UI_VERSION = "v0.9";

/** The agent-composed card tool. */
export const UI_TOOL_NAME = "show_ui";

/** The practice-quiz tool. */
export const QUIZ_TOOL_NAME = "present_quiz";

/** Tools whose calls render as A2UI cards, not rail rows. */
export const A2UI_TOOL_NAMES: ReadonlySet<string> = new Set([UI_TOOL_NAME, QUIZ_TOOL_NAME]);

/** The event the quiz card's submit button raises. */
export const QUIZ_SUBMIT_ACTION = "submit_quiz_answer";

/** Where a card's answers ride on the user message that submitted them. */
export const A2UI_REPLY_KEY = "a2ui_reply";

const MESSAGE_KINDS = [
  "createSurface",
  "updateComponents",
  "updateDataModel",
  "deleteSurface",
] as const;

/**
 * The envelope only: which protocol version, and one known message kind. The
 * renderer validates the body against the component catalog when it draws.
 */
const a2uiMessageSchema = z
  .looseObject({ version: z.literal(A2UI_VERSION) })
  .refine((message) => MESSAGE_KINDS.filter((kind) => kind in message).length === 1);

export type A2uiMessage = z.infer<typeof a2uiMessageSchema>;

/** A button press: its event, and the card it came from in its current state. */
export interface A2uiAction {
  name: string;
  context: Record<string, unknown>;
  surfaceId: string;
  /** The id of the button that was pressed. */
  sourceComponentId?: string;
  /** The surface's whole data model when the button was pressed. */
  data: Record<string, unknown>;
}

/** What a submitted card leaves on the user's message. */
export interface A2uiReply {
  surfaceId: string;
  data: Record<string, unknown>;
}

/** The user message that followed a card, if any. */
export interface CardReply {
  text: string;
  a2ui?: A2uiReply;
}

/**
 * Read a card's A2UI messages, whatever shape they arrived in.
 *
 * The artifact normally arrives parsed; a string (JSON text) is accepted too,
 * so a tool that returns the messages as its content still renders. Anything
 * else — including the tools' `Error: ...` notes — yields null.
 */
export function parseA2uiResult(result: unknown): A2uiMessage[] | null {
  let candidate = result;
  if (typeof result === "string") {
    try {
      candidate = JSON.parse(result);
    } catch {
      return null;
    }
  }
  const parsed = z.array(a2uiMessageSchema).min(1).safeParse(candidate);
  return parsed.success ? parsed.data : null;
}

function surfaceIds(messages: A2uiMessage[]): string[] {
  return messages.flatMap((message) => {
    const created = message["createSurface"] as { surfaceId?: unknown } | undefined;
    return typeof created?.surfaceId === "string" ? [created.surfaceId] : [];
  });
}

/**
 * The same card with the answers it was submitted with.
 *
 * A reopened thread has no memory of what was typed or ticked, so the data
 * model saved on the reply is replayed into the card as one more message.
 * A reply from another card (or typed by hand) leaves it untouched.
 */
export function withReplyData(messages: A2uiMessage[], reply: A2uiReply | undefined) {
  if (!reply || !surfaceIds(messages).includes(reply.surfaceId)) return messages;
  return [
    ...messages,
    {
      version: A2UI_VERSION,
      updateDataModel: { surfaceId: reply.surfaceId, path: "/", value: reply.data },
    } as A2uiMessage,
  ];
}

const a2uiReplySchema = z.object({
  surfaceId: z.string(),
  data: z.record(z.string(), z.unknown()),
});

/** The card answers saved on a user message, if it was sent from a card. */
export function readA2uiReply(additionalKwargs: unknown): A2uiReply | undefined {
  if (!additionalKwargs || typeof additionalKwargs !== "object") return undefined;
  const parsed = a2uiReplySchema.safeParse(
    (additionalKwargs as Record<string, unknown>)[A2UI_REPLY_KEY]
  );
  return parsed.success ? parsed.data : undefined;
}

type Component = Record<string, unknown> & { id?: unknown; component?: unknown };

function components(messages: A2uiMessage[], surfaceId: string): Component[] {
  return messages.flatMap((message) => {
    const update = message["updateComponents"] as
      { surfaceId?: unknown; components?: unknown } | undefined;
    return update?.surfaceId === surfaceId && Array.isArray(update.components)
      ? (update.components as Component[])
      : [];
  });
}

const bindingPath = (value: unknown): string | undefined =>
  value && typeof value === "object" && typeof (value as { path?: unknown }).path === "string"
    ? (value as { path: string }).path
    : undefined;

/**
 * The action with each picked option shown by its label.
 *
 * A ChoicePicker records option values, which the agent often makes short ids
 * (`sum_ledger`). The pressed button's context says which data path each
 * entry reads; where that path is a picker's, its values become the labels
 * the user actually saw — for the message the user sees and the agent reads.
 */
export function withChoiceLabels<T extends Pick<A2uiAction, "context" | "surfaceId">>(
  messages: A2uiMessage[],
  action: T & { sourceComponentId?: string }
): T {
  const all = components(messages, action.surfaceId);
  const button = all.find((component) => component.id === action.sourceComponentId);
  const event = (button?.["action"] as { event?: { context?: Record<string, unknown> } })?.event;
  if (!event?.context) return action;

  const labelsByPath = new Map<string, Map<string, string>>();
  for (const component of all) {
    const path = bindingPath(component["value"]);
    const options = component["options"];
    if (component.component !== "ChoicePicker" || !path || !Array.isArray(options)) continue;
    const labels = new Map<string, string>();
    for (const option of options as { label?: unknown; value?: unknown }[]) {
      if (typeof option.value === "string" && typeof option.label === "string") {
        labels.set(option.value, option.label);
      }
    }
    labelsByPath.set(path, labels);
  }

  const context = Object.fromEntries(
    Object.entries(action.context).map(([key, value]) => {
      const labels = labelsByPath.get(bindingPath(event.context?.[key]) ?? "");
      if (!labels) return [key, value];
      const relabel = (item: unknown) =>
        typeof item === "string" ? (labels.get(item) ?? item) : item;
      return [key, Array.isArray(value) ? value.map(relabel) : relabel(value)];
    })
  );
  return { ...action, context };
}

/** `submit_intake` / `approveChanges` → "Submit intake" / "Approve changes". */
export function humanize(key: string): string {
  const words = key
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[_-]+/g, " ")
    .trim()
    .toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Long answers in a list read better one per line than comma-joined. */
const INLINE_LIST_LIMIT = 60;

function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "(blank)";
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (Array.isArray(value)) {
    if (value.length === 0) return "(none)";
    const items = value.map((item) =>
      typeof item === "object" && item !== null ? JSON.stringify(item) : formatValue(item)
    );
    const inline = items.join(", ");
    return inline.length <= INLINE_LIST_LIMIT
      ? inline
      : `\n${items.map((i) => `  - ${i}`).join("\n")}`;
  }
  return JSON.stringify(value);
}

/**
 * The chat message a button press becomes: the button's event, then one
 * "Key: value" line per entry of its context — the shape `show_ui` tells the
 * agent to expect.
 */
export function formatActionReply(action: Pick<A2uiAction, "name" | "context">): string {
  const lines = Object.entries(action.context).map(([key, value]) => {
    const formatted = formatValue(value);
    // A one-per-line list starts on the next line, so no space after the colon.
    return `${humanize(key)}:${formatted.startsWith("\n") ? "" : " "}${formatted}`;
  });
  return [humanize(action.name), ...lines].join("\n");
}

/** A quiz submission is just the picked option(s), one per line. */
export function quizAnswerText(action: Pick<A2uiAction, "name" | "context">): string | null {
  if (action.name !== QUIZ_SUBMIT_ACTION) return null;
  const answer = action.context["answer"];
  if (!Array.isArray(answer)) return null;
  const picked = answer.filter((value): value is string => typeof value === "string" && !!value);
  return picked.length > 0 ? picked.join("\n") : null;
}

/** The message a press on this tool's card sends, or null to send nothing. */
export function replyTextFor(toolName: string, action: A2uiAction): string | null {
  return toolName === QUIZ_TOOL_NAME ? quizAnswerText(action) : formatActionReply(action);
}
