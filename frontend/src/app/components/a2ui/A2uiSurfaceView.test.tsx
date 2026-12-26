import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { A2uiSurfaceView } from "@/app/components/a2ui/A2uiSurfaceView";
import { QUIZ_SURFACE } from "@/app/components/a2ui/quizSurface.fixture";
import { INTAKE_SURFACE } from "@/app/components/a2ui/intakeSurface.fixture";
import { withReplyData } from "@/app/lib/a2ui";

/**
 * Find elements through shadow roots too: the catalog's components are custom
 * elements, which Testing Library's queries do not look inside.
 */
function deepQueryAll<T extends Element>(root: ParentNode, selector: string): T[] {
  const found = Array.from(root.querySelectorAll<T>(selector));
  for (const element of Array.from(root.querySelectorAll("*"))) {
    if (element.shadowRoot) found.push(...deepQueryAll<T>(element.shadowRoot, selector));
  }
  return found;
}

const radios = (root: ParentNode) => deepQueryAll<HTMLInputElement>(root, "input[type=radio]");
/** The button whose text matches, or the first one. */
const submit = (root: ParentNode, label?: string) => {
  const buttons = deepQueryAll<HTMLButtonElement>(root, "button");
  return label ? buttons.find((button) => button.textContent?.trim() === label)! : buttons[0];
};

// The real renderer, not a stub: this is the check that the payload the
// backend builds is one the A2UI library accepts, draws and wires up.
describe("A2uiSurfaceView", () => {
  it("draws the backend's quiz payload", async () => {
    const { container } = render(<A2uiSurfaceView messages={QUIZ_SURFACE} />);

    await waitFor(() => expect(radios(container)).toHaveLength(3));
    expect(container.textContent).toContain("What makes a commit durable?");
    expect(radios(container).map((radio) => radio.value)).toEqual([
      "A write-ahead log",
      "Two-phase commit",
      "A bloom filter",
    ]);
  });

  it("keeps submit disabled until an option is picked, then raises the action", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    const { container } = render(<A2uiSurfaceView messages={QUIZ_SURFACE} onAction={onAction} />);
    await waitFor(() => expect(radios(container)).toHaveLength(3));
    expect(submit(container)).toBeDisabled();

    await user.click(radios(container)[1]);
    await waitFor(() => expect(submit(container)).toBeEnabled());
    await user.click(submit(container));

    await waitFor(() => expect(onAction).toHaveBeenCalledTimes(1));
    expect(onAction).toHaveBeenCalledWith({
      name: "submit_quiz_answer",
      context: { question: "What makes a commit durable?", answer: ["Two-phase commit"] },
      surfaceId: "quiz-call_1",
      sourceComponentId: "submit",
      data: { answer: ["Two-phase commit"] },
    });
  });

  it("shows a replayed selection as chosen", async () => {
    const { container } = render(
      <A2uiSurfaceView
        messages={withReplyData(QUIZ_SURFACE, {
          surfaceId: "quiz-call_1",
          data: { answer: ["Two-phase commit"] },
        })}
      />
    );

    await waitFor(() => expect(radios(container)).toHaveLength(3));
    await waitFor(() =>
      expect(radios(container).map((radio) => radio.checked)).toEqual([false, true, false])
    );
  });

  it("draws an agent-composed form and sends back every bound answer", async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    const { container } = render(<A2uiSurfaceView messages={INTAKE_SURFACE} onAction={onAction} />);
    const textInputs = () =>
      deepQueryAll<HTMLInputElement>(container, "input:not([type])," + "input[type=text]");
    await waitFor(() => expect(deepQueryAll(container, "textarea")).toHaveLength(1));
    expect(textInputs()[0].value).toBe("Senior Backend Engineer");

    // The date check keeps the button disabled until the date is filled in.
    expect(submit(container, "Save details")).toBeDisabled();
    const date = deepQueryAll<HTMLInputElement>(container, "input[type=date]")[0];
    await user.type(date, "2026-12-20");
    await user.click(
      deepQueryAll<HTMLButtonElement>(container, "button").find(
        (button) => button.textContent?.trim() === "Coding"
      )!
    );
    await user.type(deepQueryAll<HTMLTextAreaElement>(container, "textarea")[0], "Panel of four");
    await waitFor(() => expect(submit(container, "Save details")).toBeEnabled());
    await user.click(submit(container, "Save details"));

    await waitFor(() => expect(onAction).toHaveBeenCalledTimes(1));
    expect(onAction.mock.calls[0][0]).toMatchObject({
      name: "submit_intake",
      surfaceId: "ui-call_7",
      context: {
        role: "Senior Backend Engineer",
        interview_date: "2026-12-20",
        rounds: ["Coding"],
        notes: "Panel of four",
      },
    });
  });

  it("refuses a malformed surface instead of half-rendering it", () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});

    render(
      <A2uiSurfaceView
        messages={[
          { version: "v0.9", updateComponents: { surfaceId: "never-created", components: [] } },
        ]}
      />
    );

    expect(screen.getByText("This card could not be displayed.")).toBeInTheDocument();
    consoleError.mockRestore();
  });
});
