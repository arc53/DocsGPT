import { useState } from 'react';

/**
 * Names the chat a page shows, for what must not carry over to the next one:
 * another chat, or a new chat with another agent, keeps the page mounted (a
 * route change does not remount it).
 *
 * Args:
 *   conversationId: The open chat, or null while a new one has no id.
 *   agentId: The agent in the URL, if any.
 *   queries: The chat's turns.
 *   isNewChatRoute: Whether the URL can be a new chat's. The shared agent's
 *     page names no chat in its URL, so there it always can.
 *
 * Returns:
 *   A number that goes up with every other chat, but not when the server
 *   gives the new chat its id.
 */
export function useChatKey({
  conversationId,
  agentId,
  queries,
  isNewChatRoute,
}: {
  conversationId: string | null;
  agentId: string | undefined;
  queries: { prompt: string }[];
  isNewChatRoute: boolean;
}): number {
  // The first prompt sent while the chat had no id. The id the server then
  // assigns belongs to that chat; a chat opened from the sidebar while the
  // URL is still a new chat's starts with another prompt.
  const [unsavedFirstPrompt, setUnsavedFirstPrompt] = useState<string | null>(
    null,
  );
  const firstPrompt = queries[0]?.prompt ?? null;
  if (conversationId === null && unsavedFirstPrompt !== firstPrompt)
    setUnsavedFirstPrompt(firstPrompt);

  const [chatKey, setChatKey] = useState(0);
  const [prevConversationId, setPrevConversationId] = useState(conversationId);
  const [prevAgentId, setPrevAgentId] = useState(agentId);
  const conversationChanged = prevConversationId !== conversationId;
  const agentChanged = prevAgentId !== agentId;
  if (conversationChanged || agentChanged) {
    const isServerAssignedId =
      prevConversationId === null &&
      conversationId !== null &&
      isNewChatRoute &&
      unsavedFirstPrompt !== null &&
      unsavedFirstPrompt === firstPrompt;
    // Another agent's new chat keeps the null id, so only the agent tells
    // it apart; a draft or armed send must not carry over to that agent.
    const isNewChatForAnotherAgent =
      agentChanged && prevConversationId === null && !conversationId;
    setPrevConversationId(conversationId);
    setPrevAgentId(agentId);
    if (
      (conversationChanged && !isServerAssignedId) ||
      isNewChatForAnotherAgent
    )
      setChatKey((key) => key + 1);
  }
  return chatKey;
}
