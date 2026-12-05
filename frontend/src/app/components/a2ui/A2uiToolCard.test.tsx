import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { A2uiToolCard } from "@/app/components/a2ui/A2uiToolCard";
import { INTAKE_SURFACE } from "@/app/components/a2ui/intakeSurface.fixture";
import { QUIZ_SURFACE } from "@/app/components/a2ui/quizSurface.fixture";
import type { A2uiAction, A2uiMessage } from "@/app/lib/a2ui";
import type { ToolCall } from "@/app/types/types";

// The renderer is loaded lazily and has its own test against the real
// library; here it is the card's decisions that matter. The stub's buttons
// raise the actions a real card would.
vi.mock("@/app/components/a2ui/A2uiSurfaceView", () => ({
  A2uiSurfaceView: ({
    messages,
    onAction,
  }: {
    messages: A2uiMessage[];
    onAction?: (action: A2uiAction) => void;
  }) => (
    <div data-testid="surface" data-messages={JSON.stringify(messages)}>
      <button
        onClick={() =>
          onAction?.({
            name: "submit_intake",
            context: { role: "Staff Engineer", rounds: ["Coding"] },
            surfaceId: "ui-call_7",
            data: { role: "Staff Engineer", rounds: ["Coding"], notes: "" },
          })
        }
      >
        submit intake
      </button>
      <button
        onClick={() =>
          onAction?.({
            name: "submit_quiz_answer",
            context: { answer: ["Two-phase commit"] },
            surfaceId: "quiz-call_1",
            data: { answer: ["Two-phase commit"] },
          })
        }
      >
        submit quiz
      </button>
    </div>
  ),
}));

function call(overrides: Partial<ToolCall> = {}): ToolCall {
  return {
    id: "call_7",
    name: "show_ui",
    args: { components: [] },
    status: "completed",
    result: "The card is shown. End your turn now.",
    artifact: INTAKE_SURFACE,
    ...overrides,
  };
}

const surfaceMessages = async (): Promise<A2uiMessage[]> =>
  JSON.parse((await screen.findByTestId("surface")).dataset.messages ?? "[]");

describe("A2uiToolCard", () => {
  it("shows a placeholder while the tool is still running", () => {
    render(<A2uiToolCard toolCall={call({ result: undefined, artifact: undefined })} canAnswer />);

    expect(screen.getByText("Preparing a card…")).toBeInTheDocument();
    expect(screen.queryByTestId("surface")).not.toBeInTheDocument();
  });

  it("shows the first line of the tool's error instead of a card", () => {
    render(
      <A2uiToolCard
        toolCall={call({
          result: "Error: the card was not shown.\n- components[3] (TextField 'role')…",
          artifact: undefined,
        })}
        canAnswer
      />
    );

    expect(screen.getByText("Error: the card was not shown.")).toBeInTheDocument();
    expect(screen.queryByText(/components\[3\]/)).not.toBeInTheDocument();
  });

  it("draws the artifact, not the note the model read", async () => {
    render(<A2uiToolCard toolCall={call()} canAnswer />);

    expect(await surfaceMessages()).toEqual(INTAKE_SURFACE);
    expect(screen.getByLabelText("Card from the agent")).not.toHaveAttribute("inert");
  });

  it("falls back to a result that is itself the card", async () => {
    render(
      <A2uiToolCard
        toolCall={call({ result: JSON.stringify(INTAKE_SURFACE), artifact: undefined })}
        canAnswer
      />
    );

    expect(await surfaceMessages()).toEqual(INTAKE_SURFACE);
  });

  it("sends a press as a readable message with the card's data", async () => {
    const onReply = vi.fn();
    render(<A2uiToolCard toolCall={call()} canAnswer onReply={onReply} />);

    await userEvent.click(await screen.findByText("submit intake"));

    expect(onReply).toHaveBeenCalledExactlyOnceWith(
      "Submit intake\nRole: Staff Engineer\nRounds: Coding",
      {
        surfaceId: "ui-call_7",
        data: { role: "Staff Engineer", rounds: ["Coding"], notes: "" },
      }
    );
  });

  it("keeps the quiz's short answer format", async () => {
    const onReply = vi.fn();
    render(
      <A2uiToolCard
        toolCall={call({ id: "call_1", name: "present_quiz", artifact: QUIZ_SURFACE })}
        canAnswer
        onReply={onReply}
      />
    );

    expect(screen.getByLabelText("Practice question")).toBeInTheDocument();
    await userEvent.click(await screen.findByText("submit quiz"));

    expect(onReply).toHaveBeenCalledExactlyOnceWith("Two-phase commit", {
      surfaceId: "quiz-call_1",
      data: { answer: ["Two-phase commit"] },
    });
  });

  it("locks an answered card and replays what was sent", async () => {
    const data = { role: "Staff Engineer", date: "2026-12-20", rounds: ["Coding"], notes: "" };
    render(
      <A2uiToolCard
        toolCall={call()}
        reply={{ text: "Submit intake…", a2ui: { surfaceId: "ui-call_7", data } }}
        canAnswer={false}
      />
    );

    expect((await surfaceMessages()).at(-1)).toEqual({
      version: "v0.9",
      updateDataModel: { surfaceId: "ui-call_7", path: "/", value: data },
    });
    expect(screen.getByLabelText("Card from the agent")).toHaveAttribute("inert");
  });

  it("locks without replaying when the user typed a reply instead", async () => {
    render(<A2uiToolCard toolCall={call()} reply={{ text: "skip it" }} canAnswer={false} />);

    expect(await surfaceMessages()).toEqual(INTAKE_SURFACE);
    expect(screen.getByLabelText("Card from the agent")).toHaveAttribute("inert");
  });
});
