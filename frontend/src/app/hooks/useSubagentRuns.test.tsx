import { useLayoutEffect } from "react";
import { act, render, screen } from "@testing-library/react";
import { AIMessage } from "@langchain/core/messages";
import type { Assistant } from "@langchain/langgraph-sdk";
import { SubagentDiscovery } from "@langchain/langgraph-sdk/stream";
import { useMessages, useStream, useToolCalls } from "@langchain/react";
import { useQueryState } from "nuqs";
import { ChatMessage } from "@/app/components/ChatMessage";
import { useChat } from "@/app/hooks/useChat";
import { fetchAgentFiles } from "@/app/lib/agentFiles";
import { useClient } from "@/providers/ClientProvider";

// Everything between the SDK's discovery and the rendered card is real —
// including SubagentDiscovery, whose timestamps are what these tests are about.
// Only the stream handle around it and useChat's unrelated I/O are stubbed.
const emptyQueue = vi.hoisted(() => ({ entries: [], size: 0 }));
vi.mock("@langchain/react", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useStream: vi.fn(),
  useSubmissionQueue: () => emptyQueue,
  useToolCalls: vi.fn(),
  useMessages: vi.fn(),
}));
vi.mock("nuqs", () => ({ useQueryState: vi.fn() }));
vi.mock("@/providers/ClientProvider", () => ({ useClient: vi.fn() }));
vi.mock("@/app/lib/agentFiles", () => ({
  fetchAgentFiles: vi.fn(),
  getAgentFileSources: vi.fn(),
  resolveStoreLocation: vi.fn(),
  writeAgentFile: vi.fn(),
}));

const assistant = { assistant_id: "asst-1", graph_id: "career_agent" } as Assistant;
const client = { threads: {} };

const taskArgs = (id: string) => ({
  subagent_type: "hiring-recon",
  description: `Research ${id}`,
});
const taskCall = (...ids: string[]) => ({
  type: "ai",
  id: `ai-${ids.join("-")}`,
  content: "",
  tool_calls: ids.map((id) => ({ id, name: "task", args: taskArgs(id) })),
});
const toolMessage = (id: string) => ({ type: "tool", tool_call_id: id, content: "Done." });

type DiscoveryEvent = Parameters<SubagentDiscovery["push"]>[0];

let discovery: SubagentDiscovery;
let isLoading: boolean;
let isThreadLoading: boolean;
let chat: ReturnType<typeof useChat>;
let rerender: (ui: React.ReactElement) => void;

function Chat({ ids }: { ids: string[] }) {
  const value = useChat({ activeAssistant: assistant });
  useLayoutEffect(() => {
    chat = value;
  });
  return ids.map((id) => (
    <ChatMessage
      key={id}
      message={new AIMessage({ id: `ai-${id}`, content: "" })}
      toolCalls={[{ id, name: "task", args: taskArgs(id), status: "completed" }]}
      isLoading={value.isLoading}
      stream={value.stream}
      subagentRuns={value.subagentRuns}
    />
  ));
}

let shownIds: string[];
const flush = () => act(async () => rerender(<Chat ids={shownIds} />));

/** Mount the page on `ids`: a new thread, or (after `reload`) an existing one. */
async function openPage(ids: string[]) {
  shownIds = ids;
  ({ rerender } = render(<Chat ids={ids} />));
  await flush();
}

const advance = (seconds: number) => vi.advanceTimersByTime(seconds * 1000);

/** Deliver events the way the pump does, rendering after each one. */
async function emit(method: "tools" | "values", data: unknown) {
  discovery.push({
    type: "event",
    method,
    params: { namespace: [], timestamp: Date.now(), data },
  } as unknown as DiscoveryEvent);
  await flush();
}
const taskStarted = (id: string) =>
  emit("tools", {
    event: "tool-started",
    tool_call_id: id,
    tool_name: "task",
    input: taskArgs(id),
  });
const taskFinished = (id: string) =>
  emit("tools", { event: "tool-finished", tool_call_id: id, output: toolMessage(id) });
const taskFailed = (id: string) =>
  emit("tools", { event: "tool-error", tool_call_id: id, message: "boom" });
const values = (...messages: unknown[]) => emit("values", { messages });

/**
 * Hydrate from a checkpoint like StreamController does: the snapshot is reset
 * and fetched, then discovery is seeded and `isThreadLoading` cleared in one
 * synchronous block, so React only ever renders the two together.
 */
async function hydrate(...messages: unknown[]) {
  discovery.reset();
  isLoading = false;
  isThreadLoading = true;
  await flush();
  advance(0.2);
  discovery.seedFromCheckpointMessages(messages);
  isThreadLoading = false;
  await flush();
}

/** A fresh page load of a thread whose checkpoint holds `messages`. */
async function openExistingThread(ids: string[], ...messages: unknown[]) {
  isThreadLoading = true;
  await openPage(ids);
  await hydrate(...messages);
}

async function send(text = "Thanks! What does that mean for me?") {
  act(() => chat.sendMessage(text));
  isLoading = true;
  await flush();
}

async function endRun() {
  isLoading = false;
  await flush();
}

const DURATION = /^(<1s|(\d+m )?\d+s)$/;
const shownDurations = () => screen.queryAllByText(DURATION).map((el) => el.textContent);

beforeEach(() => {
  // Timers drive the Date the SDK stamps snapshots with; nothing here waits.
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-07-01T10:00:00Z") });
  discovery = new SubagentDiscovery();
  isLoading = false;
  isThreadLoading = false;
  vi.mocked(useQueryState).mockReturnValue(["thread-1", vi.fn()] as never);
  vi.mocked(useClient).mockReturnValue(client as never);
  vi.mocked(fetchAgentFiles).mockResolvedValue([]);
  vi.mocked(useToolCalls).mockReturnValue([]);
  vi.mocked(useMessages).mockReturnValue([]);
  vi.mocked(useStream).mockImplementation(
    () =>
      ({
        submit: vi.fn().mockResolvedValue(undefined),
        respond: vi.fn().mockResolvedValue(undefined),
        stop: vi.fn().mockResolvedValue(undefined),
        values: {},
        messages: [],
        interrupts: [],
        isLoading,
        isThreadLoading,
        subagents: discovery.snapshot,
      }) as never
  );
});

afterEach(() => {
  vi.useRealTimers();
});

describe("subagent card durations", () => {
  describe("live run", () => {
    it("shows how long the subagent ran", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      expect(shownDurations()).toEqual([]);

      advance(165);
      await taskFinished("a");
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual(["2m 45s"]);
    });

    it("keeps each time while siblings and the main agent carry on", async () => {
      await openPage(["a", "b"]);
      await send();
      await values(taskCall("a", "b"));
      advance(20);
      await taskFinished("a");
      advance(40);
      await taskFinished("b");
      // The superstep's values event re-stamps both, as does every later one.
      await values(taskCall("a", "b"), toolMessage("a"), toolMessage("b"));
      advance(30);
      await values(taskCall("a", "b"), toolMessage("a"), toolMessage("b"));

      expect(shownDurations()).toEqual(["20s", "1m 00s"]);
    });

    it("times through an approval pause, which is one run", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(10);
      await endRun();
      advance(5);
      act(() => chat.resumeInterrupt({ decisions: [{ type: "approve" }] }));
      isLoading = true;
      await taskStarted("a");
      advance(15);
      await taskFinished("a");

      expect(shownDurations()).toEqual(["30s"]);
    });

    it("hides sub-second runs", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(0.9);
      await taskFinished("a");

      expect(shownDurations()).toEqual([]);
    });
  });

  describe("live run, then a follow-up without a reload", () => {
    it("keeps the original time", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(42);
      await taskFinished("a");
      await values(taskCall("a"), toolMessage("a"));
      await endRun();

      advance(60);
      await send();
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual(["42s"]);
    });

    it("times only the new subagents when the follow-up starts some", async () => {
      await openPage(["a", "b"]);
      await send();
      await taskStarted("a");
      advance(42);
      await taskFinished("a");
      await endRun();

      advance(60);
      await send();
      await values(taskCall("a"), toolMessage("a"));
      await taskStarted("b");
      advance(7);
      await taskFinished("b");

      expect(shownDurations()).toEqual(["42s", "7s"]);
    });

    it("keeps a failed subagent's time", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(9);
      await taskFailed("a");
      await endRun();

      advance(60);
      await send();
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual(["9s"]);
    });

    it("shows no time for a stopped subagent the follow-up closes out", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(5);
      act(() => chat.stopStream());
      await endRun();

      advance(60);
      await send();
      // The backend answers the dangling task call at the start of the next
      // turn, and the SDK reads that ToolMessage as the subagent completing.
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual([]);
    });
  });

  describe("reload", () => {
    it("shows no time for finished subagents", async () => {
      await openExistingThread(["a"], taskCall("a"), toolMessage("a"));

      expect(screen.getByText("Complete")).toBeInTheDocument();
      expect(shownDurations()).toEqual([]);
    });

    it("shows no time for a subagent that was mid-run, even once it finishes", async () => {
      await openExistingThread(["a"], taskCall("a"));
      isLoading = true;
      await flush();
      expect(screen.getByText("Running")).toBeInTheDocument();

      // The pump replays the start, then delivers the rest live.
      await taskStarted("a");
      advance(30);
      await taskFinished("a");

      expect(screen.getByText("Complete")).toBeInTheDocument();
      expect(shownDurations()).toEqual([]);
    });

    it("still times a subagent that starts after the reload", async () => {
      await openExistingThread(["a", "b"], taskCall("a"), toolMessage("a"));
      isLoading = true;
      await flush();
      advance(3);
      await taskStarted("b");
      advance(25);
      await taskFinished("b");

      expect(shownDurations()).toEqual(["25s"]);
    });

    it("forgets live times when the thread is left and reopened", async () => {
      await openPage(["a"]);
      await send();
      await taskStarted("a");
      advance(42);
      await taskFinished("a");
      await endRun();
      expect(shownDurations()).toEqual(["42s"]);

      advance(5);
      await hydrate();
      await hydrate(taskCall("a"), toolMessage("a"));
      advance(5);
      await send();
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual([]);
    });
  });

  describe("reload, then a follow-up", () => {
    it("shows no time when later values re-stamp the old subagents", async () => {
      await openExistingThread(["a", "b"], taskCall("a", "b"), toolMessage("a"), toolMessage("b"));
      expect(shownDurations()).toEqual([]);

      advance(11);
      await send();
      await values(taskCall("a", "b"), toolMessage("a"), toolMessage("b"));

      expect(screen.getAllByText("Complete")).toHaveLength(2);
      expect(shownDurations()).toEqual([]);
    });

    it("shows no time when the deferred pump replays the finished run", async () => {
      await openExistingThread(["a"], taskCall("a"), toolMessage("a"));

      advance(11);
      await send();
      await taskStarted("a");
      await taskFinished("a");

      expect(shownDurations()).toEqual([]);
    });

    it("shows no time for a stopped subagent restored as running", async () => {
      await openExistingThread(["a"], taskCall("a"));

      advance(11);
      await send();
      await values(taskCall("a"), toolMessage("a"));

      expect(shownDurations()).toEqual([]);
    });
  });
});
