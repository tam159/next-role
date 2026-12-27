import { render, screen } from "@testing-library/react";
import { AIMessage, HumanMessage } from "@langchain/core/messages";
import type { BaseMessage } from "@langchain/core/messages";
import type { AnyStream, SubagentDiscoverySnapshot } from "@langchain/react";
import { ChatMessage } from "@/app/components/ChatMessage";
import type { ApprovalsBundle } from "@/app/hooks/useInterruptApprovals";
import type { PendingApproval, ToolCall } from "@/app/types/types";

vi.mock("@/app/components/MarkdownContent", () => ({
  MarkdownContent: ({ content }: { content: string }) => (
    <div data-testid="markdown">{content}</div>
  ),
}));

vi.mock("@/app/components/ToolCallBox", () => ({
  ToolCallBox: ({
    toolCall,
    approval,
    onDecide,
  }: {
    toolCall: ToolCall;
    approval?: PendingApproval;
    onDecide?: (approval: PendingApproval, decision: unknown) => void;
  }) => (
    <div
      data-testid={`tool-call-box-${toolCall.id}`}
      data-name={toolCall.name}
      data-approval={approval?.actionRequest.name ?? ""}
      data-has-decide={onDecide ? "yes" : "no"}
    />
  ),
}));

vi.mock("@/app/components/charts/ChartCard", () => ({
  ChartCard: ({ toolCall }: { toolCall: { id: string } }) => (
    <div data-testid="chart-card" data-call={toolCall.id} />
  ),
}));
vi.mock("@/app/components/a2ui/A2uiToolCard", () => ({
  A2uiToolCard: ({
    toolCall,
    reply,
    canAnswer,
    onReply,
  }: {
    toolCall: { id: string };
    reply?: { text: string };
    canAnswer: boolean;
    onReply?: (text: string, a2ui: unknown) => void;
  }) => (
    <button
      data-testid={`a2ui-card-${toolCall.id}`}
      data-reply={reply?.text ?? ""}
      data-can-answer={String(canAnswer)}
      onClick={() => onReply?.("picked", { surfaceId: "s", data: {} })}
    />
  ),
}));
vi.mock("@/app/components/SubagentCard", () => ({
  SubagentCard: ({
    snapshot,
    taskToolCall,
  }: {
    snapshot: SubagentDiscoverySnapshot;
    taskToolCall: ToolCall;
  }) => <div data-testid={`subagent-card-${taskToolCall.id}`} data-snapshot-name={snapshot.name} />,
  QueuedSubagentCard: ({ name }: { name: string }) => (
    <div data-testid={`queued-subagent-card-${name}`} />
  ),
}));

vi.mock("@/app/components/BackgroundSubagentCard", () => ({
  BackgroundSubagentCard: ({
    toolCall,
    tasks,
  }: {
    toolCall: ToolCall;
    tasks?: Record<string, { status: string }>;
  }) => (
    <div data-testid={`background-card-${toolCall.id}`} data-task={tasks?.["thread-9"]?.status} />
  ),
}));

function makeStream(subagents = new Map<string, SubagentDiscoverySnapshot>()): AnyStream {
  return { subagents } as unknown as AnyStream;
}

function renderMessage(
  message: BaseMessage,
  props: Partial<React.ComponentProps<typeof ChatMessage>> = {}
) {
  return render(<ChatMessage message={message} toolCalls={[]} stream={makeStream()} {...props} />);
}

const toolCall = (overrides: Partial<ToolCall> = {}): ToolCall => ({
  id: "call-1",
  name: "internet_search",
  args: { query: "acme" },
  status: "completed",
  ...overrides,
});

describe("ChatMessage", () => {
  it("renders a human message as a plain user bubble", () => {
    renderMessage(new HumanMessage("Please review my CV"));

    const text = screen.getByText("Please review my CV");
    expect(text.tagName).toBe("P");
    // User text is not routed through MarkdownContent and gets no avatar.
    expect(screen.queryByTestId("markdown")).not.toBeInTheDocument();
    expect(screen.queryByAltText("NextRole")).not.toBeInTheDocument();
  });

  it("renders AI text through MarkdownContent with the avatar", () => {
    renderMessage(new AIMessage("## Summary\nLooks solid overall."));

    expect(screen.getByTestId("markdown")).toHaveTextContent("Summary Looks solid overall.");
    expect(screen.getByAltText("NextRole")).toBeInTheDocument();
  });

  it("renders the merged tool run headed by this message as ToolCallBoxes", () => {
    renderMessage(new AIMessage(""), {
      toolBatches: [
        [toolCall({ id: "a1", name: "internet_search" })],
        [toolCall({ id: "b2", name: "read_file", args: { path: "/x" } })],
      ],
    });

    expect(screen.getByTestId("tool-call-box-a1")).toHaveAttribute("data-name", "internet_search");
    expect(screen.getByTestId("tool-call-box-b2")).toHaveAttribute("data-name", "read_file");
  });

  it("renders no tool boxes when this message's calls belong to an earlier head", () => {
    renderMessage(new AIMessage(""), {
      toolCalls: [toolCall({ id: "a1", name: "internet_search" })],
      toolBatches: null,
    });

    expect(screen.queryByTestId("tool-call-box-a1")).not.toBeInTheDocument();
  });

  it("routes the pending approval to exactly its tool call box by id", () => {
    const approval: PendingApproval = {
      key: "int1:0",
      interruptId: "int1",
      index: 0,
      total: 1,
      actionRequest: { name: "write_file", args: { path: "/tmp/a.md" } },
    };
    const approvals = {
      approvalByToolCallId: new Map([["a1", approval]]),
      unassignedApprovals: [],
      pendingApprovals: [approval],
      interruptedToolCallIds: new Set(["a1"]),
      queuedDecisions: new Map(),
      decide: vi.fn(),
      claimedKeySet: new Set<string>(),
      registerSubagentClaims: vi.fn(),
    } as unknown as ApprovalsBundle;
    renderMessage(new AIMessage(""), {
      toolBatches: [
        [
          toolCall({ id: "a1", name: "write_file", status: "interrupted" }),
          toolCall({ id: "b2", name: "execute" }),
        ],
      ],
      approvals,
    });

    // Approvals are routed by tool-call ID; every box receives onDecide.
    const interrupted = screen.getByTestId("tool-call-box-a1");
    expect(interrupted).toHaveAttribute("data-approval", "write_file");
    expect(interrupted).toHaveAttribute("data-has-decide", "yes");
    expect(screen.getByTestId("tool-call-box-b2")).toHaveAttribute("data-approval", "");
  });

  it("renders a SubagentCard for a task call once its discovery snapshot exists", () => {
    const task = toolCall({
      id: "task-1",
      name: "task",
      args: { subagent_type: "researcher", description: "Dig into Acme" },
      status: "pending",
    });
    const snapshot = { id: "task-1", name: "researcher" } as SubagentDiscoverySnapshot;
    renderMessage(new AIMessage(""), {
      toolCalls: [task],
      stream: makeStream(new Map([["task-1", snapshot]])),
    });

    expect(screen.getByTestId("subagent-card-task-1")).toHaveAttribute(
      "data-snapshot-name",
      "researcher"
    );
    // Task calls never render as plain tool call boxes.
    expect(screen.queryByTestId("tool-call-box-task-1")).not.toBeInTheDocument();
    expect(screen.queryByTestId("queued-subagent-card-researcher")).not.toBeInTheDocument();
  });

  it("renders a queued subagent card for a task call before discovery lands", () => {
    const task = toolCall({
      id: "task-1",
      name: "task",
      args: { subagent_type: "researcher" },
      status: "pending",
    });
    renderMessage(new AIMessage(""), { toolCalls: [task] });

    expect(screen.getByTestId("queued-subagent-card-researcher")).toBeInTheDocument();
    expect(screen.queryByTestId("subagent-card-task-1")).not.toBeInTheDocument();
  });

  it("ignores task calls that have no subagent_type yet", () => {
    renderMessage(new AIMessage(""), {
      toolCalls: [toolCall({ id: "task-1", name: "task", args: {} })],
    });

    expect(screen.queryByTestId("subagent-card-task-1")).not.toBeInTheDocument();
    expect(screen.queryByTestId("queued-subagent-card-undefined")).not.toBeInTheDocument();
    expect(screen.queryByTestId("tool-call-box-task-1")).not.toBeInTheDocument();
  });

  it("shows the thinking indicator while loading with no content or tool calls", () => {
    renderMessage(new AIMessage(""), { isLoading: true });

    expect(screen.getByText("Working through your request")).toBeInTheDocument();
  });

  it("renders a chart call as its own card, not a tool-rail row", () => {
    // Charts are the answer, not a step toward it, and the rail collapses when
    // a run ends — so they get a card next to the subagent cards instead.
    renderMessage(new AIMessage("Here is the trend"), {
      toolCalls: [toolCall({ id: "chart-1", name: "create_chart" })],
      toolBatches: [[toolCall({ id: "chart-1", name: "create_chart" })]],
    });

    expect(screen.getByTestId("chart-card")).toHaveAttribute("data-call", "chart-1");
  });

  it("renders both A2UI tools as cards wired to the reply and the answer handler", () => {
    const onCardReply = vi.fn();
    renderMessage(new AIMessage(""), {
      toolCalls: [
        toolCall({ id: "quiz-1", name: "present_quiz" }),
        toolCall({ id: "ui-1", name: "show_ui" }),
      ],
      cardReply: { text: "Two-phase commit" },
      canAnswerCard: true,
      onCardReply,
    });

    const quiz = screen.getByTestId("a2ui-card-quiz-1");
    expect(screen.getByTestId("a2ui-card-ui-1")).toBeInTheDocument();
    expect(quiz).toHaveAttribute("data-reply", "Two-phase commit");
    expect(quiz).toHaveAttribute("data-can-answer", "true");
    quiz.click();
    expect(onCardReply).toHaveBeenCalledExactlyOnceWith("picked", { surfaceId: "s", data: {} });
  });

  it("keeps an A2UI card locked unless told it can be answered", () => {
    renderMessage(new AIMessage(""), {
      toolCalls: [toolCall({ id: "ui-1", name: "show_ui" })],
    });

    expect(screen.getByTestId("a2ui-card-ui-1")).toHaveAttribute("data-can-answer", "false");
  });
});

describe("background subagents", () => {
  it("draws the start tool as a card of its own, with what the main agent knows of it", () => {
    const stream = {
      subagents: new Map(),
      values: { async_tasks: { "thread-9": { status: "running" } } },
    } as unknown as AnyStream;
    const toolCall: ToolCall = {
      id: "start-1",
      name: "start_async_task",
      args: { subagent_type: "hiring-recon", description: "Research Acme" },
      status: "completed",
    };
    render(<ChatMessage message={new AIMessage("")} toolCalls={[toolCall]} stream={stream} />);

    expect(screen.getByTestId("background-card-start-1")).toHaveAttribute("data-task", "running");
  });

  it.each([
    ["success", "hiring-recon finished"],
    ["error", "hiring-recon didn't finish"],
    ["cancelled", "hiring-recon was stopped"],
  ])("shows a %s report as a note, never as the user's own message", (status, note) => {
    const message = new HumanMessage({
      content: "<task-notification>internal text</task-notification>",
      additional_kwargs: {
        lc_source: "async_subagent",
        lc_data: { task_id: "thread-9", agent_name: "hiring-recon", status },
      },
    });
    render(<ChatMessage message={message} toolCalls={[]} stream={makeStream()} />);

    expect(screen.getByText(note)).toBeInTheDocument();
    expect(screen.queryByText(/internal text/)).not.toBeInTheDocument();
  });
});
