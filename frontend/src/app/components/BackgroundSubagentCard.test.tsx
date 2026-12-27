import { render as renderBare, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AIMessage, HumanMessage } from "@langchain/core/messages";
import { useStream } from "@langchain/react";
import { toast } from "sonner";
import { SWRConfig } from "swr";
import { BackgroundSubagentCard } from "@/app/components/BackgroundSubagentCard";
import type { BackgroundTasks } from "@/app/lib/backgroundTasks";
import type { ToolCall } from "@/app/types/types";
import { useClient } from "@/providers/ClientProvider";

vi.mock("@langchain/react", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@langchain/react")>()),
  useStream: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/providers/ClientProvider", () => ({ useClient: vi.fn() }));

const TASK = "0197c000-0000-7000-8000-00000000000a";
const args = { subagent_type: "hiring-recon", description: "Research Acme" };
const started: ToolCall = {
  id: "call-1",
  name: "start_async_task",
  args,
  result: `Launched async subagent. task_id: ${TASK}`,
  status: "completed",
};
const tasks = (status: string): BackgroundTasks => ({
  [TASK]: { task_id: TASK, agent_name: "hiring-recon", status },
});
const search = {
  id: "s1",
  callId: "s1",
  name: "web_search",
  args: { query: "acme" },
  status: "finished",
  output: { results: [{ title: "Acme", url: "https://acme.example" }] },
};
const runs = { list: vi.fn(), cancel: vi.fn() };
const hydrate = vi.fn();

function showThread(state: Record<string, unknown> = {}) {
  vi.mocked(useStream).mockReturnValue({
    messages: [new HumanMessage("Research Acme")],
    toolCalls: [],
    isLoading: false,
    isThreadLoading: false,
    error: undefined,
    hydrate,
    ...state,
  } as unknown as ReturnType<typeof useStream>);
}

const render = (card: React.ReactElement) =>
  renderBare(<SWRConfig value={{ provider: () => new Map() }}>{card}</SWRConfig>);

beforeEach(() => {
  vi.clearAllMocks();
  runs.list.mockResolvedValue([{ run_id: "r1", status: "running" }]);
  runs.cancel.mockResolvedValue(undefined);
  vi.mocked(useClient).mockReturnValue({ runs } as unknown as ReturnType<typeof useClient>);
  showThread({ isLoading: true });
});

it("follows the subagent's own thread while it works", () => {
  showThread({ isLoading: true, toolCalls: [search] });
  const onSources = vi.fn();
  render(
    <BackgroundSubagentCard toolCall={started} tasks={tasks("running")} onSources={onSources} />
  );

  expect(useStream).toHaveBeenCalledWith(
    expect.objectContaining({ assistantId: "hiring_recon", threadId: TASK, watchThread: true })
  );
  expect(screen.getByText("Running")).toBeInTheDocument();
  expect(screen.getByText("in the background")).toBeInTheDocument();
  expect(screen.getByText("1 tool")).toBeInTheDocument();
  expect(onSources).toHaveBeenCalledWith(TASK, [
    expect.objectContaining({ url: "https://acme.example" }),
  ]);
});

it("holds no connection open once the main agent knows the result", () => {
  showThread({ messages: [new HumanMessage("Research Acme"), new AIMessage("Wrote it.")] });
  render(<BackgroundSubagentCard toolCall={started} tasks={tasks("success")} />);

  expect(useStream).toHaveBeenCalledWith(expect.objectContaining({ watchThread: false }));
  expect(screen.getByText("Complete")).toBeInTheDocument();
  expect(screen.getByText("Wrote it.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Stop/ })).not.toBeInTheDocument();
});

it("shows how long it worked once it ended, and not before", async () => {
  const run = { created_at: "2026-07-01T10:00:00Z", updated_at: "2026-07-01T10:02:35Z" };
  // The server is still writing down the end when the card first asks.
  runs.list.mockResolvedValueOnce([{ ...run, status: "running" }]);
  runs.list.mockResolvedValue([{ ...run, status: "success" }]);
  const { unmount } = render(
    <BackgroundSubagentCard toolCall={started} tasks={tasks("running")} />
  );
  expect(runs.list).not.toHaveBeenCalled();
  unmount();

  render(<BackgroundSubagentCard toolCall={started} tasks={tasks("success")} />);

  expect(await screen.findByText("2m 35s", {}, { timeout: 3000 })).toBeInTheDocument();
});

it("stops the subagent's run", async () => {
  render(<BackgroundSubagentCard toolCall={started} tasks={tasks("running")} />);

  await userEvent.click(screen.getByRole("button", { name: "Stop hiring-recon" }));

  expect(runs.cancel).toHaveBeenCalledWith(TASK, "r1");
});

describe("when its run was replaced and the page missed the new one", () => {
  const cutOff = Object.assign(new Error("superseded"), { name: "UserInterrupt" });
  const call = new AIMessage({
    content: "",
    tool_calls: [{ id: "c1", name: "web_search", args: {} }],
  });

  it("stays running, can be stopped, and joins the new run", async () => {
    showThread({ error: cutOff, messages: [call] });
    render(<BackgroundSubagentCard toolCall={started} tasks={tasks("running")} />);

    expect(screen.getByText("Running")).toBeInTheDocument();
    await waitFor(() => expect(hydrate).toHaveBeenCalledWith(TASK));
    expect(screen.queryByText("Incomplete")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop hiring-recon" })).toBeInTheDocument();
  });

  it("is incomplete once the server has nothing left to run", async () => {
    runs.list.mockResolvedValue([{ run_id: "r1", status: "interrupted" }]);
    showThread({ error: cutOff, messages: [call] });
    render(<BackgroundSubagentCard toolCall={started} tasks={tasks("running")} />);

    expect(await screen.findByText("Incomplete")).toBeInTheDocument();
    expect(hydrate).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /^Stop/ })).not.toBeInTheDocument();
  });
});

it("says so when stopping fails", async () => {
  runs.list.mockRejectedValue(new Error("offline"));
  render(<BackgroundSubagentCard toolCall={started} tasks={tasks("running")} />);

  await userEvent.click(screen.getByRole("button", { name: "Stop hiring-recon" }));

  await waitFor(() => expect(toast.error).toHaveBeenCalled());
  expect(screen.getByRole("button", { name: "Stop hiring-recon" })).toBeEnabled();
});

it.each([
  [undefined, "Queued"],
  ["Failed to launch async subagent 'hiring-recon': 429", "Failed"],
])("opens no thread without a task id (%s)", (result, label) => {
  render(<BackgroundSubagentCard toolCall={{ ...started, result }} />);

  expect(screen.getByText(label)).toBeInTheDocument();
  expect(useStream).not.toHaveBeenCalled();
});
