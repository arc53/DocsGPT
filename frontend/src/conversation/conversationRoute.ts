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
    const sharedResponse = await userService.getSharedAgent(
      data.shared_token,
      token,
    );
    if (sharedResponse.ok) {
      const agent: Agent = await sharedResponse.json();
      return { path: sharedAgentPath(agent.shared_token), agent: null };
    }
  }

  const agentResponse = await userService.getAgent(data.agent_id, token);
  if (!agentResponse.ok) return plain;
  const agent: Agent = await agentResponse.json();
  if (agent.shared_token) {
    return { path: sharedAgentPath(agent.shared_token), agent: null };
  }
  return { path: agentChatPath(data.agent_id, index), agent };
}
