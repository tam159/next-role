import { AIMessage, HumanMessage, ToolMessage } from "@langchain/core/messages";
import type { Client } from "@langchain/langgraph-sdk";
import {
  backgroundDuration,
  backgroundNotice,
  finalAnswer,
  liveStatus,
  settledStatus,
  startedTaskId,
  stopBackgroundTask,
} from "@/app/lib/backgroundTasks";

const TASK = "0197c000-0000-7000-8000-00000000000a";
const idle = { isLoading: false, isThreadLoading: false, error: undefined };
const human = new HumanMessage("Research Acme");
const calling = new AIMessage({
  content: "",
  tool_calls: [{ id: "c1", name: "web_search", args: {} }],
});

describe("startedTaskId", () => {
  it("reads the id from the start tool's answer, and none from a refusal", () => {
    expect(startedTaskId(`Launched async subagent. task_id: ${TASK}`)).toBe(TASK);
    expect(startedTaskId("Failed to launch async subagent 'hiring-recon': 429")).toBeUndefined();
    expect(startedTaskId(undefined)).toBeUndefined();
  });
});

describe("liveStatus", () => {
  it.each([
    ["active while its run streams", { isLoading: true }, [human], "active"],
    ["active while the thread loads", { isThreadLoading: true }, [], "active"],
    ["pending until its run starts", {}, [human], "pending"],
    ["completed once it answered", {}, [human, new AIMessage("Wrote it.")], "completed"],
    ["error when the run failed", { error: new Error("boom") }, [human, calling], "error"],
    ["incomplete when it was cut off", {}, [human, calling], "incomplete"],
  ])("is %s", (_, state, messages, expected) => {
    expect(liveStatus({ ...idle, ...state, messages })).toBe(expected);
  });

  // The live stream and the reloaded thread report the same stop differently.
  it.each([
    Object.assign(new Error("run stopped"), { name: "UserInterrupt" }),
    new Error("CancelledError()"),
    "CancelledError()",
  ])("doesn't call a stopped run failed: %s", (error) => {
    expect(liveStatus({ ...idle, error, messages: [human, calling] })).toBe("incomplete");
  });
});

it("settledStatus is undefined until the main agent knows how the task ended", () => {
  const task = (status: string) => ({ task_id: TASK, agent_name: "hiring-recon", status });
  expect(settledStatus(undefined)).toBeUndefined();
  expect(settledStatus(task("running"))).toBeUndefined();
  expect(settledStatus(task("success"))).toBe("completed");
  expect(settledStatus(task("cancelled"))).toBe("incomplete");
  expect(settledStatus(task("timeout"))).toBe("error");
});

it("finalAnswer is the closing message, not a step on the way", () => {
  expect(finalAnswer([human, new AIMessage("Wrote it.")])).toBe("Wrote it.");
  expect(finalAnswer([human, calling])).toBeUndefined();
  expect(
    finalAnswer([calling, new ToolMessage({ content: "ok", tool_call_id: "c1" })])
  ).toBeUndefined();
});

it("backgroundNotice tells a subagent's report from what the user wrote", () => {
  const report = new HumanMessage({
    content: "<task-notification>…",
    additional_kwargs: {
      lc_source: "async_subagent",
      lc_data: { task_id: TASK, agent_name: "hiring-recon", status: "success" },
    },
  });
  expect(backgroundNotice(report)).toEqual({ name: "hiring-recon", status: "success" });
  expect(backgroundNotice(human)).toBeNull();
});

describe("backgroundDuration", () => {
  const run = (status: string, from: string, to: string) => ({
    status,
    created_at: `2026-07-01T10:${from}Z`,
    updated_at: `2026-07-01T10:${to}Z`,
  });
  const duration = (...runs: ReturnType<typeof run>[]) =>
    backgroundDuration({ runs: { list: async () => runs } } as unknown as Client, TASK);

  it("adds up the subagent's runs, without the time between them", async () => {
    expect(await duration(run("success", "00:00", "02:35"))).toBe("2m 35s");
    expect(await duration(run("success", "09:00", "09:30"), run("success", "00:00", "01:00"))).toBe(
      "1m 30s"
    );
  });

  it("waits for the last run to end", async () => {
    expect(
      await duration(run("running", "09:00", "09:00"), run("success", "00:00", "01:00"))
    ).toBeUndefined();
  });
});

it("stopBackgroundTask cancels only that thread's runs in flight, waiting ones first", async () => {
  const cancelled: unknown[] = [];
  const runs = {
    list: vi.fn().mockResolvedValue([
      { run_id: "running", status: "running" },
      { run_id: "waiting", status: "pending" },
      { run_id: "done", status: "success" },
    ]),
    cancel: vi.fn((...args: unknown[]) => Promise.resolve(void cancelled.push(args))),
    cancelMany: vi.fn(),
  };

  await stopBackgroundTask({ runs } as unknown as Client, TASK);

  expect(runs.list).toHaveBeenCalledWith(TASK);
  expect(cancelled).toEqual([
    [TASK, "waiting"],
    [TASK, "running"],
  ]);
  expect(runs.cancelMany).not.toHaveBeenCalled();
});
