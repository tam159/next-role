import type { Client } from "@langchain/langgraph-sdk";

/** First segment of the store namespace the backend reads (`backend/agents/steering.py`). */
const STEERING_NAMESPACE = "steering";

/**
 * Asks the thread's active run to take a queued message before its next model
 * call, once the tools and subagents it is running are done. If that run ends
 * first, the message starts its own run as usual.
 */
export async function requestSteer(client: Client, threadId: string, runId: string): Promise<void> {
  await client.store.putItem([STEERING_NAMESPACE, threadId], runId, {
    requested_at: new Date().toISOString(),
  });
}
