import { agentChatPath, sharedAgentPath } from '../agents/paths';
import { Agent } from '../agents/types';
import userService from '../api/services/userService';
import type { ConversationAgentFields } from './conversationSlice';

/**
 * Where a loaded chat lives (owned agent / shared agent / none) and the
 * agent its page shows.
 *
 * Someone else's agent opens on its link page when the reader may see the
 * link (the server sends `shared_token` only then). A reader it is withheld
 * from, such as a team viewer, opens the chat with the agent as far as they
 * may read it, and a chat whose agent they can't read opens on its own.
 *
 * Args:
 *   index: The conversation id.
 *   data: The loaded chat's agent fields.
 *   token: The session token.
 */
export async function resolveConversationRoute(
  index: string,
  data: ConversationAgentFields,
  token: string | null,
): Promise<{ path: string; agent: Agent | null }> {
  const plain = { path: `/c/${index}`, agent: null };
  if (!data.agent_id) return plain;

  if (data.is_shared_usage && data.shared_token) {
    const agent = await readAgent(() =>
      userService.getSharedAgent(data.shared_token as string, token),
    );
    if (agent)
      return { path: sharedAgentPath(agent.shared_token), agent: null };
  }

  // A failed lookup still opens the chat, without its agent.
  const agent = await readAgent(() =>
    userService.getAgent(data.agent_id as string, token),
  );
  if (!agent) return plain;
  if (agent.shared_token) {
    return { path: sharedAgentPath(agent.shared_token), agent: null };
  }
  return { path: agentChatPath(data.agent_id, index), agent };
}

/**
 * The agent a lookup returns, or null when it is refused, fails or answers
 * with something unreadable.
 *
 * Args:
 *   lookup: The request for the agent.
 */
async function readAgent(
  lookup: () => Promise<Response>,
): Promise<Agent | null> {
  try {
    const response = await lookup();
    if (!response.ok) return null;
    return (await response.json()) as Agent;
  } catch {
    return null;
  }
}
