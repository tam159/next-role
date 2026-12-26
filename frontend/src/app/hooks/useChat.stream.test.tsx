import { act, render, screen, waitFor } from "@testing-library/react";
import { AIMessage } from "@langchain/core/messages";
import { Client, type Assistant } from "@langchain/langgraph-sdk";
import { useQueryState } from "nuqs";
import { toast } from "sonner";
import { ChatMessage } from "@/app/components/ChatMessage";
import { useChat } from "@/app/hooks/useChat";
import { extractStringFromMessageContent } from "@/app/utils/utils";
import { useClient } from "@/providers/ClientProvider";

// The whole `@langchain/react` engine is real here, talking to a fake Agent
// Server over HTTP. useChat's other tests stub `useStream`, so they can't see
// the SDK change how it reports a refused run or an unfinished subagent.
vi.mock("nuqs", () => ({ useQueryState: vi.fn() }));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/providers/ClientProvider", () => ({ useClient: vi.fn() }));
vi.mock("@/app/lib/agentFiles", () => ({
  fetchAgentFiles: vi.fn().mockResolvedValue([]),
  getAgentFileSources: vi.fn(),
}));

const assistant = { assistant_id: "asst-1", graph_id: "career_agent" } as Assistant;
const THREAD = "0197c000-0000-7000-8000-000000000001";
const OTHER_THREAD = "0197c000-0000-7000-8000-000000000009";
const RUN = "0197c000-0000-7000-8000-000000000002";
/** Ids the server gives queued runs, in order. */
const QUEUED = ["0197c000-0000-7000-8000-000000000003", "0197c000-0000-7000-8000-000000000004"];
const taskArgs = { subagent_type: "hiring-recon", description: "Research Acme" };
const human = { type: "human", id: "h1", content: "Prep me" };
const taskCall = {
  type: "ai",
  id: "ai-1",
  content: "",
  tool_calls: [{ id: "call-1", name: "task", args: taskArgs, type: "tool_call" }],
};
const taskResult = { type: "tool", id: "t1", tool_call_id: "call-1", content: "Report ready." };

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

/** One server-sent event stream the test writes to. */
function eventStream() {
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start: (c) => void (controller = c) });
  return {
    response: new Response(body, {
      headers: {
        "content-type": "text/event-stream",
        "content-location": `/threads/${THREAD}/runs/${RUN}`,
      },
    }),
    send: (event: string, data: unknown) =>
      act(async () => {
        controller.enqueue(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
        await new Promise((resolve) => setTimeout(resolve, 20));
      }),
    /** Fails the body when its request is aborted, as `fetch` does. */
    abortWith: (signal: AbortSignal | null | undefined) =>
      signal?.addEventListener("abort", () => controller.error(signal.reason)),
    end: () =>
      act(async () => {
        controller.close();
        await new Promise((resolve) => setTimeout(resolve, 20));
      }),
  };
}

let saved: unknown[];
let pending: unknown[];
let activeRuns: unknown[];
let runStream: ReturnType<typeof eventStream>;
let startRun: () => Response;
let started: Record<string, unknown>[];
let queuedRuns: { run_id: string; created_at: string; kwargs: Record<string, unknown> }[];
let refuseQueued: Response | null;
let cancelled: string[];
let joined: string[];
let steered: string[];
let refuseSteer: boolean;
let chat: ReturnType<typeof useChat>;

/** The Agent Server routes the engine calls. */
async function server(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const { pathname, searchParams } = new URL(String(input instanceof Request ? input.url : input));
  const method = init?.method ?? "GET";
  if (pathname === "/info") {
    return json({ flags: { stream_namespaces: true, stream_lifecycle: true } });
  }
  if (pathname.endsWith("/runs/stream") && method === "POST") {
    started.push(JSON.parse(String(init?.body)));
    runStream.abortWith(init?.signal);
    return startRun();
  }
  if (pathname.endsWith("/runs") && method === "POST") {
    if (refuseQueued) return refuseQueued;
    const body = JSON.parse(String(init?.body));
    expect(body.multitask_strategy).toBe("enqueue");
    const run = {
      run_id: QUEUED[queuedRuns.length],
      thread_id: THREAD,
      status: "pending",
      created_at: `2026-07-01T10:00:0${queuedRuns.length}Z`,
      kwargs: { input: body.input },
    };
    queuedRuns.push(run);
    return json(run);
  }
  if (pathname === "/store/items" && method === "PUT") {
    if (refuseSteer) return json({ detail: "down" }, 500);
    const { namespace, key } = JSON.parse(String(init?.body));
    expect(namespace).toEqual(["steering", THREAD]);
    steered.push(key);
    return json({});
  }
  const cancel = /\/runs\/([^/]+)\/cancel$/.exec(pathname);
  if (cancel) {
    cancelled.push(cancel[1]);
    return json({});
  }
  const queuedStream = /\/runs\/([^/]+)\/stream$/.exec(pathname);
  if (queuedStream && QUEUED.includes(queuedStream[1])) {
    joined.push(queuedStream[1]);
    return eventStream().response;
  }
  if (pathname.endsWith(`/runs/${RUN}/stream`)) return runStream.response;
  if (pathname.endsWith(`/runs/${RUN}`)) return json(activeRuns[0] ?? {});
  if (pathname.endsWith("/runs")) {
    if (searchParams.get("status") === "running") return json(activeRuns);
    return json(pathname.includes(THREAD) ? queuedRuns : []);
  }
  if (pathname.endsWith("/history")) return json([]);
  if (pathname.endsWith("/state")) {
    return json({
      values: { messages: saved },
      next: pending.length > 0 ? ["tools"] : [],
      tasks: pending.length > 0 ? [{ id: "task-1", name: "tools", interrupts: pending }] : [],
      metadata: {},
      checkpoint: { thread_id: THREAD, checkpoint_id: "cp-1", checkpoint_ns: "" },
    });
  }
  // The thread watcher: stays open and silent.
  if (pathname.endsWith("/stream")) return eventStream().response;
  return json({});
}

function Chat() {
  const value = useChat({ activeAssistant: assistant });
  chat = value; // eslint-disable-line react-hooks/globals -- test handle
  return (
    <ChatMessage
      message={new AIMessage({ id: "ai-1", content: "" })}
      toolCalls={[{ id: "call-1", name: "task", args: taskArgs, status: "pending" }]}
      isLoading={value.isLoading}
      stream={value.stream}
      subagentRuns={value.subagentRuns}
    />
  );
}

async function openPage() {
  const page = render(<Chat />);
  await waitFor(() => expect(chat.isThreadLoading).toBe(false));
  return page;
}

async function send(text = "Prep me") {
  await act(async () => {
    chat.sendMessage(text);
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

/** What the server sends as the main agent delegates: its call, then the start. */
async function startSubagent() {
  await runStream.send("messages", [taskCall, {}]);
  await subagentStarted();
}
const subagentStarted = () =>
  runStream.send("lifecycle|tools:task-1", {
    event: "started",
    namespace: ["tools:task-1"],
    tool_call_id: "call-1",
  });
const finishSubagent = () => runStream.send("messages", [taskResult, {}]);

const advance = (seconds: number) => vi.advanceTimersByTime(seconds * 1000);

const DURATION = /^(<1s|(\d+m )?\d+s)$/;

beforeEach(() => {
  // Timers drive the Date the SDK stamps subagents with; nothing here waits.
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-07-01T10:00:00Z") });
  saved = [];
  pending = [];
  activeRuns = [];
  started = [];
  queuedRuns = [];
  refuseQueued = null;
  cancelled = [];
  joined = [];
  steered = [];
  refuseSteer = false;
  runStream = eventStream();
  startRun = () => runStream.response;
  vi.mocked(toast.error).mockClear();
  vi.mocked(useQueryState).mockReturnValue([THREAD, vi.fn()] as never);
  vi.mocked(useClient).mockReturnValue(
    new Client({
      apiUrl: "http://agent.test",
      callerOptions: { fetch: server as typeof fetch, maxRetries: 0 },
    })
  );
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useChat on the real stream engine", () => {
  it("toasts the server's reason when a run is refused over quota", async () => {
    const detail = "You've used all 10 runs for the last 24 hours.";
    startRun = () => json({ detail }, 429);
    await openPage();
    await send();

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(detail));
  });

  it("keeps a streamed Gemini reply once its signature arrives", async () => {
    const chunk = (content: unknown) => [{ type: "AIMessageChunk", id: "ai-2", content }, {}];
    const signature = { type: "text", text: "", extras: { signature: "sig" }, index: 0 };
    const reply = () => extractStringFromMessageContent(chat.messages.at(-1)!);
    await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    await runStream.send("messages", chunk("All three "));
    await runStream.send("messages", chunk("are ready."));
    expect(reply()).toBe("All three are ready.");

    await runStream.send("messages", chunk([signature]));
    expect(reply()).toBe("All three are ready.");

    const saved = { type: "ai", id: "ai-2", content: ["All three are ready.", signature] };
    await runStream.send("values", { messages: [human, saved] });
    expect(reply()).toBe("All three are ready.");
  });

  it("lists a subagent's pending approval and answers it by id", async () => {
    const value = { action_requests: [{ name: "execute", args: { command: "ls" } }] };
    await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    await startSubagent();
    await runStream.send("values", {
      messages: [human, taskCall],
      __interrupt__: [{ id: "int-1", value }],
    });
    saved = [human, taskCall];
    pending = [{ id: "int-1", value }];
    await runStream.end();
    await waitFor(() => expect(chat.interrupts).toMatchObject([{ id: "int-1", value }]));

    runStream = eventStream();
    const answer = { decisions: [{ type: "approve" }] };
    await act(async () => chat.resumeInterrupt(answer, { interruptId: "int-1" }));

    await waitFor(() => expect(started).toHaveLength(2));
    expect(started[1]).toMatchObject({ command: { resume: { "int-1": answer } } });
    expect(started[1].input ?? null).toBeNull();
  });

  it("times a subagent it watched run", async () => {
    await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    await startSubagent();
    expect(screen.getByText("Running")).toBeInTheDocument();

    advance(42);
    await finishSubagent();

    expect(screen.getByText("Complete")).toBeInTheDocument();
    expect(screen.getByText(DURATION)).toHaveTextContent("42s");
  });

  it("ends a subagent when its run is stopped", async () => {
    await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    await startSubagent();
    expect(screen.getByText("Running")).toBeInTheDocument();

    advance(9);
    saved = [human, taskCall];
    await act(async () => chat.stopStream());

    expect(await screen.findByText("Failed")).toBeInTheDocument();
    expect(screen.getByText(DURATION)).toHaveTextContent("9s");
  });

  it("shows a subagent a reopened thread left unfinished as incomplete", async () => {
    saved = [human, taskCall];
    await openPage();

    expect(await screen.findByText("Incomplete")).toBeInTheDocument();
  });

  it("shows no time for a subagent restored mid-run", async () => {
    saved = [human, taskCall];
    activeRuns = [
      {
        run_id: RUN,
        thread_id: THREAD,
        status: "running",
        kwargs: { stream_mode: ["values", "messages-tuple", "lifecycle"], subgraphs: true },
      },
    ];
    await openPage();
    expect(await screen.findByText("Running")).toBeInTheDocument();

    advance(5);
    // The first live event stamps a new start time on the restored subagent.
    await subagentStarted();
    advance(30);
    await finishSubagent();

    expect(await screen.findByText("Complete")).toBeInTheDocument();
    expect(screen.queryByText(DURATION)).not.toBeInTheDocument();
  });
});

describe("messages sent during a run, on the real stream engine", () => {
  const queuedTexts = () => chat.queuedMessages.map(({ text }) => text);

  async function openWithQueue(...texts: string[]) {
    const page = await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    for (const text of texts) await send(text);
    await waitFor(() => expect(queuedTexts()).toEqual(texts));
    return page;
  }

  it("queues them on the server and starts the next one when the run ends", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");
    expect(started).toHaveLength(1);
    expect(joined).toEqual([]);

    await runStream.end();

    await waitFor(() => expect(joined).toEqual([QUEUED[0]]));
    expect(queuedTexts()).toEqual(["Then draft a letter"]);
    expect(cancelled).toEqual([]);
  });

  /** The active run takes a queued message: its values now include it. */
  const takeMessage = (index: number) =>
    runStream.send("values", {
      messages: [human, ...(queuedRuns[index].kwargs.input as { messages: unknown[] }).messages],
    });

  it("sends one now into the run already going, without ending it", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");

    await act(async () => chat.sendQueuedNow(QUEUED[0]));

    await waitFor(() => expect(steered).toEqual([QUEUED[0]]));
    expect(chat.queuedMessages.map(({ isSteering }) => isSteering)).toEqual([true, false]);
    expect(cancelled).toEqual([]);

    await takeMessage(0);

    await waitFor(() => expect(queuedTexts()).toEqual(["Then draft a letter"]));
    expect(chat.messages.at(-1)?.content).toBe("Focus on Acme");
    expect(chat.isLoading).toBe(true);
    expect(cancelled).not.toContain(RUN);

    // The taken one must not be joined as a run of its own later.
    await runStream.end();
    await waitFor(() => expect(joined).toEqual([QUEUED[1]]));
  });

  it("sends earlier messages along, so they keep their order", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");

    await act(async () => chat.sendQueuedNow(QUEUED[1]));

    await waitFor(() => expect(steered).toEqual(QUEUED));
  });

  it("queues and sends a message now in one go", async () => {
    await openWithQueue();
    await act(async () => chat.sendMessage("Focus on Acme", { sendNow: true }));

    await waitFor(() => expect(steered).toEqual([QUEUED[0]]));
    expect(started).toHaveLength(1);
  });

  it("starts it as its own run when the current one ends without taking it", async () => {
    await openWithQueue("Focus on Acme");
    await act(async () => chat.sendQueuedNow());
    await waitFor(() => expect(steered).toEqual([QUEUED[0]]));

    await runStream.end();

    await waitFor(() => expect(joined).toEqual([QUEUED[0]]));
  });

  it("leaves it queued when the request to send it now fails", async () => {
    refuseSteer = true;
    await openWithQueue("Focus on Acme");
    await act(async () => chat.sendQueuedNow());

    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1));
    expect(chat.queuedMessages).toMatchObject([{ text: "Focus on Acme", isSteering: false }]);
  });

  it("interrupts for the next one by ending only the current run", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");

    await act(async () => chat.interruptForQueued());

    await waitFor(() => expect(joined).toEqual([QUEUED[0]]));
    expect(cancelled).toEqual([RUN]);
    expect(queuedTexts()).toEqual(["Then draft a letter"]);
  });

  it("removes one without touching the run", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");

    await act(async () => chat.removeQueued(QUEUED[0]));

    expect(cancelled).toEqual([QUEUED[0]]);
    expect(queuedTexts()).toEqual(["Then draft a letter"]);
    expect(chat.isLoading).toBe(true);
  });

  it("puts them back in the composer on Stop, before the run ends", async () => {
    await openWithQueue("Focus on Acme", "Then draft a letter");
    act(() => chat.setInput("a draft"));

    await act(async () => chat.stopStream());

    await waitFor(() => expect(cancelled).toEqual([...QUEUED, RUN]));
    expect(chat.input).toBe("Focus on Acme\n\nThen draft a letter\n\na draft");
    expect(queuedTexts()).toEqual([]);
    expect(joined).toEqual([]);
  });

  it("keeps them queued when another thread is opened", async () => {
    const page = await openWithQueue("Focus on Acme");

    vi.mocked(useQueryState).mockReturnValue([OTHER_THREAD, vi.fn()] as never);
    await act(async () => page.rerender(<Chat />));
    await waitFor(() => expect(chat.isThreadLoading).toBe(false));
    expect(queuedTexts()).toEqual([]);
    expect(cancelled).toEqual([]);

    activeRuns = [{ run_id: RUN, thread_id: THREAD, status: "running", kwargs: {} }];
    runStream = eventStream();
    vi.mocked(useQueryState).mockReturnValue([THREAD, vi.fn()] as never);
    await act(async () => page.rerender(<Chat />));
    await waitFor(() => expect(queuedTexts()).toEqual(["Focus on Acme"]));
    expect(cancelled).toEqual([]);
  });

  it("gives the text back when the server refuses to queue it", async () => {
    const detail = "You've used all 10 runs for the last 24 hours.";
    refuseQueued = json({ detail }, 429);
    await openPage();
    await send();
    await runStream.send("metadata", { run_id: RUN });
    await send("Focus on Acme");

    await waitFor(() => expect(toast.error).toHaveBeenCalledExactlyOnceWith(detail));
    expect(chat.input).toBe("Focus on Acme");
    expect(queuedTexts()).toEqual([]);
  });
});
