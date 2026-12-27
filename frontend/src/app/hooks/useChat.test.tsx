import { act, renderHook, waitFor } from "@testing-library/react";
import { HumanMessage } from "@langchain/core/messages";
import { useStream } from "@langchain/react";
import type { Assistant } from "@langchain/langgraph-sdk";
import { useQueryState } from "nuqs";
import { useClient } from "@/providers/ClientProvider";
import {
  fetchAgentFiles,
  getAgentFileSources,
  resolveStoreLocation,
  writeAgentFile,
  type AgentFile,
} from "@/app/lib/agentFiles";
import { deleteAgentFile } from "@/app/lib/uploadFiles";
import { getConfig, isModelOverrideEnabled, type StandaloneConfig } from "@/lib/config";
import { toast } from "sonner";
import type { AgentFileSources } from "@/app/config/agentFiles";
import { useChat } from "@/app/hooks/useChat";

const emptyQueue = vi.hoisted(() => ({ entries: [], size: 0 }));
vi.mock("@langchain/react", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useStream: vi.fn(),
  useSubmissionQueue: () => emptyQueue,
}));
vi.mock("nuqs", () => ({ useQueryState: vi.fn() }));
vi.mock("@/providers/ClientProvider", () => ({ useClient: vi.fn() }));
vi.mock("@/app/lib/agentFiles", () => ({
  fetchAgentFiles: vi.fn(),
  getAgentFileSources: vi.fn(),
  resolveStoreLocation: vi.fn(),
  writeAgentFile: vi.fn(),
}));
vi.mock("@/app/lib/uploadFiles", () => ({ deleteAgentFile: vi.fn() }));
vi.mock("@/lib/config", () => ({ getConfig: vi.fn(), isModelOverrideEnabled: vi.fn(() => true) }));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));

const useStreamMock = vi.mocked(useStream);
const useQueryStateMock = vi.mocked(useQueryState);
const useClientMock = vi.mocked(useClient);
const fetchAgentFilesMock = vi.mocked(fetchAgentFiles);
const getAgentFileSourcesMock = vi.mocked(getAgentFileSources);
const resolveStoreLocationMock = vi.mocked(resolveStoreLocation);
const writeAgentFileMock = vi.mocked(writeAgentFile);
const deleteAgentFileMock = vi.mocked(deleteAgentFile);
const getConfigMock = vi.mocked(getConfig);

const assistant = {
  assistant_id: "asst-123",
  graph_id: "career_agent",
  config: { configurable: { base_key: "base" }, tags: ["prod"] },
} as unknown as Assistant;

const careerSources: AgentFileSources = {
  store: { namespacePrefix: ["career_agent"], pathPrefixes: ["/processed/"] },
  artifacts: { pathPrefixes: ["/upload/", "/tailored_resume/"] },
};

const artifactFile: AgentFile = {
  path: "/upload/cv.md",
  content: "old artifact content",
  encoding: "utf-8",
  source: "artifact",
  sourceKey: "/upload/cv.md",
};

const stateFile: AgentFile = {
  path: "/notes.md",
  content: "keep",
  encoding: "utf-8",
  source: "state",
  sourceKey: "/notes.md",
};

function makeStream(overrides: Record<string, unknown> = {}) {
  return {
    submit: vi.fn().mockResolvedValue(undefined),
    respond: vi.fn().mockResolvedValue(undefined),
    stop: vi.fn().mockResolvedValue(undefined),
    values: { files: {}, todos: [] } as Record<string, unknown>,
    messages: [] as unknown[],
    isLoading: false,
    isThreadLoading: false,
    interrupt: undefined as unknown,
    subagents: new Map(),
    ...overrides,
  };
}

async function setup(
  opts: {
    stream?: ReturnType<typeof makeStream>;
    threadId?: string | null;
    agentFiles?: AgentFile[];
    sources?: AgentFileSources;
    config?: StandaloneConfig | null;
    activeAssistant?: Assistant | null;
  } = {}
) {
  const {
    stream = makeStream(),
    threadId = "thread-1",
    agentFiles = [],
    sources = undefined,
    config = null,
    activeAssistant = assistant,
  } = opts;

  const setThreadId = vi.fn();
  const client = {
    threads: { updateState: vi.fn().mockResolvedValue(undefined) },
    runs: {
      list: vi.fn().mockResolvedValue([{ run_id: "run-1", status: "running" }]),
      cancel: vi.fn().mockResolvedValue(undefined),
    },
  };

  useQueryStateMock.mockReturnValue([threadId, setThreadId] as never);
  useClientMock.mockReturnValue(client as never);
  useStreamMock.mockReturnValue(stream as never);
  getConfigMock.mockReturnValue(config);
  getAgentFileSourcesMock.mockReturnValue(sources);
  resolveStoreLocationMock.mockReturnValue(null);
  fetchAgentFilesMock.mockResolvedValue(agentFiles);
  writeAgentFileMock.mockResolvedValue(undefined);
  deleteAgentFileMock.mockResolvedValue(undefined);

  const onHistoryRevalidate = vi.fn();
  const utils = renderHook(() => useChat({ activeAssistant, onHistoryRevalidate }));
  // Flush the mount-time refreshFiles() chain so extendedFiles settles inside act.
  await act(async () => {});
  return { ...utils, stream, client, setThreadId, onHistoryRevalidate };
}

const lastStreamArgs = () => useStreamMock.mock.calls.at(-1)?.[0] as any;

beforeEach(() => {
  vi.clearAllMocks();
});

describe("useStream wiring", () => {
  it("passes assistant id, client, thread id, and history callbacks", async () => {
    const { client, setThreadId, onHistoryRevalidate } = await setup();

    const args = lastStreamArgs();
    expect(args.assistantId).toBe("asst-123");
    expect(args.client).toBe(client);
    expect(args.threadId).toBe("thread-1");
    expect(args.onThreadId).toBe(setThreadId);

    args.onCreated();
    args.onCompleted();
    expect(onHistoryRevalidate).toHaveBeenCalledTimes(2);
  });

  it("holds the thread back until the assistant resolves", async () => {
    await setup({ activeAssistant: null, threadId: "t-existing" });

    const args = lastStreamArgs();
    expect(args.assistantId).toBe("");
    expect(args.threadId).toBeNull();
  });
});

describe("sendMessage", () => {
  it("submits a human message with the merged assistant + model-override config", async () => {
    const { result, stream, onHistoryRevalidate } = await setup({
      config: {
        deploymentUrl: "http://x",
        assistantId: "a",
        mainAgentModel: "claude-big",
        subagentModel: "claude-small",
      },
    });

    act(() => {
      result.current.sendMessage("hi");
    });

    expect(stream.submit).toHaveBeenCalledTimes(1);
    const [payload, options] = stream.submit.mock.calls[0];
    expect(payload.messages).toHaveLength(1);
    expect(payload.messages[0]).toBeInstanceOf(HumanMessage);
    expect(payload.messages[0].content).toBe("hi");
    expect(options).toMatchObject({
      config: {
        tags: ["prod"],
        recursion_limit: 125,
        configurable: {
          base_key: "base",
          main_agent_model: "claude-big",
          subagent_model: "claude-small",
        },
      },
    });
    expect(onHistoryRevalidate).toHaveBeenCalledTimes(1);
  });

  it("drops stored model overrides when the deployment pins its models", async () => {
    vi.mocked(isModelOverrideEnabled).mockReturnValueOnce(false);
    const { result, stream } = await setup({
      config: { deploymentUrl: "http://x", assistantId: "a", mainAgentModel: "claude-big" },
    });

    act(() => {
      result.current.sendMessage("hi");
    });

    const [, options] = stream.submit.mock.calls[0];
    expect(options.config.configurable).toEqual({ base_key: "base" });
  });

  it("toasts the server's reason when a run is refused over quota", async () => {
    const { result, stream } = await setup();
    act(() => {
      result.current.sendMessage("hi");
    });

    const [, options] = stream.submit.mock.calls[0];
    act(() => options.onError(new Error("model overloaded")));
    expect(toast.error).not.toHaveBeenCalled();

    const detail = "You've used all 10 runs for the last 24 hours.";
    act(() => options.onError({ status: 429, text: JSON.stringify({ detail }) }));
    expect(toast.error).toHaveBeenCalledWith(detail);
  });

  it("sends null for both models when no user config is stored", async () => {
    const { result, stream } = await setup({ config: null });

    act(() => {
      result.current.sendMessage("hello");
    });

    const [, options] = stream.submit.mock.calls[0];
    expect(options.config).toEqual({
      tags: ["prod"],
      recursion_limit: 125,
      configurable: { base_key: "base", main_agent_model: null, subagent_model: null },
    });
  });

  it("clears an override on the next run once its setting is blanked", async () => {
    const connection = { deploymentUrl: "http://x", assistantId: "a" };
    const { result, stream } = await setup({
      config: { ...connection, mainAgentModel: "claude-big", subagentModel: "claude-small" },
    });
    const sentConfigurable = () => stream.submit.mock.calls.at(-1)?.[1].config.configurable;

    act(() => {
      result.current.sendMessage("first");
    });
    expect(sentConfigurable()).toMatchObject({
      main_agent_model: "claude-big",
      subagent_model: "claude-small",
    });

    // Explicit nulls: the server would otherwise reuse the thread's stored values.
    getConfigMock.mockReturnValue({ ...connection, subagentModel: "claude-other" });
    act(() => {
      result.current.sendMessage("second");
    });
    expect(sentConfigurable()).toMatchObject({
      main_agent_model: null,
      subagent_model: "claude-other",
    });
  });

  it("falls back to the assistant's own model when the setting is blank", async () => {
    const { result, stream } = await setup({
      activeAssistant: {
        ...assistant,
        config: { configurable: { main_agent_model: "assistant-model" } },
      } as unknown as Assistant,
    });

    act(() => {
      result.current.sendMessage("hi");
    });

    const [, options] = stream.submit.mock.calls[0];
    expect(options.config.configurable).toEqual({
      main_agent_model: "assistant-model",
      subagent_model: null,
    });
  });
});

describe("resumeInterrupt / stopStream", () => {
  it("responds to the interrupt with the value and merged config, then revalidates", async () => {
    const { result, stream, onHistoryRevalidate } = await setup();

    act(() => {
      result.current.resumeInterrupt({ decision: "approve" });
    });

    expect(stream.respond).toHaveBeenCalledTimes(1);
    expect(stream.respond).toHaveBeenCalledWith(
      { decision: "approve" },
      {
        config: {
          tags: ["prod"],
          configurable: { base_key: "base", main_agent_model: null, subagent_model: null },
        },
      }
    );
    expect(onHistoryRevalidate).toHaveBeenCalledTimes(1);
  });

  it("stopStream stops the stream", async () => {
    const { result, stream } = await setup();

    act(() => {
      result.current.stopStream();
    });

    expect(stream.stop).toHaveBeenCalledTimes(1);
  });
});

describe("stream state passthrough", () => {
  it("exposes todos, files, email, messages, flags, interrupt, and subagents", async () => {
    const todos = [{ id: "t1", content: "do it", status: "pending" }];
    const email = { id: "e1", subject: "offer" };
    const interrupt = { action_requests: [] };
    const messages = [{ id: "m1" }];
    const subagents = new Map([["call-1", { id: "call-1", startedAt: new Date() }]]);
    const stream = makeStream({
      values: { files: {}, todos, email },
      isLoading: true,
      isThreadLoading: true,
      interrupt,
      messages,
      subagents,
    });

    const { result } = await setup({ stream, agentFiles: [stateFile] });

    expect(result.current.todos).toBe(todos);
    expect(result.current.email).toBe(email);
    expect(result.current.isLoading).toBe(true);
    expect(result.current.isThreadLoading).toBe(true);
    expect(result.current.interrupt).toBe(interrupt);
    expect(result.current.messages).toBe(messages);
    expect(result.current.subagents).toBe(subagents);
    await waitFor(() => expect(result.current.files).toEqual({ "/notes.md": "keep" }));
  });

  it("defaults todos to an empty array when the stream has none", async () => {
    const { result } = await setup({ stream: makeStream({ values: {} }) });
    expect(result.current.todos).toEqual([]);
  });
});

describe("setFiles", () => {
  it("writes the full state map through threads.updateState when no external sources", async () => {
    const { result, client } = await setup({ sources: undefined });
    fetchAgentFilesMock.mockClear();

    await act(async () => {
      await result.current.setFiles({ "/a.md": "hello" });
    });

    expect(client.threads.updateState).toHaveBeenCalledTimes(1);
    expect(client.threads.updateState).toHaveBeenCalledWith("thread-1", {
      values: { files: { "/a.md": "hello" } },
    });
    expect(writeAgentFileMock).not.toHaveBeenCalled();
    expect(fetchAgentFilesMock).not.toHaveBeenCalled();
  });

  it("is a no-op without a threadId when no external sources", async () => {
    const { result, client } = await setup({ sources: undefined, threadId: null });

    await act(async () => {
      await result.current.setFiles({ "/a.md": "hello" });
    });

    expect(client.threads.updateState).not.toHaveBeenCalled();
  });

  it("routes a changed artifact file to writeAgentFile with its existing sourceKey", async () => {
    const { result, client } = await setup({ sources: careerSources, agentFiles: [artifactFile] });
    await waitFor(() => expect(result.current.files["/upload/cv.md"]).toBe("old artifact content"));
    fetchAgentFilesMock.mockClear();

    await act(async () => {
      await result.current.setFiles({ "/upload/cv.md": "new artifact content" });
    });

    expect(writeAgentFileMock).toHaveBeenCalledTimes(1);
    expect(writeAgentFileMock).toHaveBeenCalledWith({
      client,
      threadId: "thread-1",
      graphId: "career_agent",
      file: { ...artifactFile, content: "new artifact content" },
    });
    expect(client.threads.updateState).not.toHaveBeenCalled();
    // Refetches to pick up new modified_at.
    expect(fetchAgentFilesMock).toHaveBeenCalledTimes(1);
  });

  it("routes a new path matching a store pathPrefix to a synthesized store write", async () => {
    const { result, client } = await setup({ sources: careerSources });
    resolveStoreLocationMock.mockImplementation((_cfg, path) =>
      path.startsWith("/processed/")
        ? { namespace: ["career_agent", "processed"], key: path.slice("/processed".length) }
        : null
    );

    await act(async () => {
      await result.current.setFiles({ "/processed/report.md": "store body" });
    });

    expect(resolveStoreLocationMock).toHaveBeenCalledWith(
      careerSources.store,
      "/processed/report.md"
    );
    expect(writeAgentFileMock).toHaveBeenCalledTimes(1);
    expect(writeAgentFileMock).toHaveBeenCalledWith({
      client,
      threadId: "thread-1",
      graphId: "career_agent",
      file: {
        path: "/processed/report.md",
        content: "store body",
        encoding: "utf-8",
        source: "store",
        sourceKey: "/processed/report.md",
      },
    });
    expect(client.threads.updateState).not.toHaveBeenCalled();
  });

  it("routes a new path under an artifact prefix to an artifact write with the virtual path", async () => {
    const { result, client } = await setup({ sources: careerSources });

    await act(async () => {
      await result.current.setFiles({ "/upload/new.pdf": "pdf bytes" });
    });

    expect(writeAgentFileMock).toHaveBeenCalledTimes(1);
    expect(writeAgentFileMock).toHaveBeenCalledWith({
      client,
      threadId: "thread-1",
      graphId: "career_agent",
      file: {
        path: "/upload/new.pdf",
        content: "pdf bytes",
        encoding: "utf-8",
        source: "artifact",
        sourceKey: "/upload/new.pdf",
      },
    });
    expect(client.threads.updateState).not.toHaveBeenCalled();
  });

  it("falls back to a state update for unmatched new paths, carrying unchanged state files", async () => {
    const { result, client } = await setup({
      sources: careerSources,
      agentFiles: [stateFile, artifactFile],
    });
    await waitFor(() => expect(Object.keys(result.current.files)).toHaveLength(2));

    await act(async () => {
      await result.current.setFiles({
        "/notes.md": "keep",
        "/upload/cv.md": "old artifact content",
        "/random/new.md": "fresh",
      });
    });

    expect(writeAgentFileMock).not.toHaveBeenCalled();
    expect(client.threads.updateState).toHaveBeenCalledTimes(1);
    expect(client.threads.updateState).toHaveBeenCalledWith("thread-1", {
      values: { files: { "/notes.md": "keep", "/random/new.md": "fresh" } },
    });
  });

  it("routes a changed state file through a single state update", async () => {
    const { result, client } = await setup({ sources: careerSources, agentFiles: [stateFile] });
    await waitFor(() => expect(result.current.files["/notes.md"]).toBe("keep"));

    await act(async () => {
      await result.current.setFiles({ "/notes.md": "edited note" });
    });

    expect(writeAgentFileMock).not.toHaveBeenCalled();
    expect(client.threads.updateState).toHaveBeenCalledWith("thread-1", {
      values: { files: { "/notes.md": "edited note" } },
    });
  });
});

describe("removeFiles", () => {
  it("aggregates a mixed batch: deletes artifact files, errors for state and unknown paths", async () => {
    const pdfArtifactFile: AgentFile = {
      path: "/upload/cv.pdf",
      content: "pdf",
      encoding: "utf-8",
      source: "artifact",
      sourceKey: "/upload/cv.pdf",
    };
    const { result } = await setup({
      sources: careerSources,
      agentFiles: [pdfArtifactFile, stateFile],
    });
    await waitFor(() => expect(Object.keys(result.current.files)).toHaveLength(2));
    fetchAgentFilesMock.mockClear();

    let outcome: Awaited<ReturnType<typeof result.current.removeFiles>> | undefined;
    await act(async () => {
      outcome = await result.current.removeFiles(["/upload/cv.pdf", "/notes.md", "/ghost.md"]);
    });

    expect(outcome).toEqual({
      deleted: ["/upload/cv.pdf"],
      errors: [
        { path: "/notes.md", reason: "Only artifact files can be deleted from the UI" },
        { path: "/ghost.md", reason: "File not found: /ghost.md" },
      ],
    });
    expect(deleteAgentFileMock).toHaveBeenCalledTimes(1);
    expect(deleteAgentFileMock).toHaveBeenCalledWith("/upload/cv.pdf");
    // Refreshes the file list after the batch.
    expect(fetchAgentFilesMock).toHaveBeenCalledTimes(1);
  });
});

describe("appendUploadNote", () => {
  it("writes the formatted note into an empty composer and bumps the focus nonce", async () => {
    const { result } = await setup();

    act(() => {
      result.current.appendUploadNote(["cv.pdf", "jd.md"]);
    });

    expect(result.current.input).toBe("Uploaded: cv.pdf, jd.md\n");
    expect(result.current.focusComposerNonce).toBe(1);
  });

  it("appends below existing draft text, collapsing trailing newlines", async () => {
    const { result } = await setup();

    act(() => {
      result.current.setInput("draft note\n\n");
    });
    act(() => {
      result.current.appendUploadNote(["cv.pdf"]);
    });

    expect(result.current.input).toBe("draft note\n\nUploaded: cv.pdf\n");
  });

  it("is a no-op for an empty filename list", async () => {
    const { result } = await setup();

    act(() => {
      result.current.appendUploadNote([]);
    });

    expect(result.current.input).toBe("");
    expect(result.current.focusComposerNonce).toBe(0);
  });
});

describe("background subagents", () => {
  const task = (id: string, status: string) => ({
    task_id: id,
    agent_name: "hiring-recon",
    status,
  });

  it("stops the ones still working along with the main run", async () => {
    const stream = makeStream({
      isLoading: true,
      values: { async_tasks: { a: task("a", "running"), b: task("b", "success") } },
    });
    const { result, client } = await setup({ stream });

    await act(async () => result.current.stopStream());

    expect(stream.stop).toHaveBeenCalled();
    expect(client.runs.cancel.mock.calls).toEqual([["a", "run-1"]]);
  });

  it("keeps the web sources each one reports", async () => {
    const { result } = await setup();
    const source = { id: "s1", title: "Acme", url: "https://acme.example", toolCallId: "t1" };

    act(() => result.current.reportBackgroundSources("a", [source]));

    expect(result.current.backgroundSources.get("a")).toEqual([source]);
  });
});
