import apiClient from '../client';
import endpoints from '../endpoints';

const conversationService = {
  answer: (
    data: any,
    token: string | null,
    signal: AbortSignal,
    headers: Record<string, string> = {},
  ): Promise<any> =>
    apiClient.post(endpoints.CONVERSATION.ANSWER, data, token, headers, signal),
  answerStream: (
    data: any,
    token: string | null,
    signal: AbortSignal,
    headers: Record<string, string> = {},
  ): Promise<any> =>
    apiClient.post(
      endpoints.CONVERSATION.ANSWER_STREAMING,
      data,
      token,
      headers,
      signal,
    ),
  feedback: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.CONVERSATION.FEEDBACK, data, token, {}),
  getConversation: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.CONVERSATION.CONVERSATION(id), token, {}),
  tailMessage: (messageId: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.CONVERSATION.MESSAGE_TAIL(messageId), token, {}),
  /** Send an instruction to the answer that is still being written. */
  steerMessage: (
    messageId: string,
    instruction: string,
    token: string | null,
    steeringId?: string,
  ): Promise<any> =>
    apiClient.post(
      endpoints.CONVERSATION.MESSAGE_STEER(messageId),
      { instruction, steering_id: steeringId },
      token,
      {},
    ),
  getConversations: (
    token: string | null,
    before?: { date: string; id: string },
  ): Promise<any> =>
    apiClient.get(
      before
        ? `${endpoints.CONVERSATION.CONVERSATIONS}?${new URLSearchParams({
            before: before.date,
            before_id: before.id,
          }).toString()}`
        : endpoints.CONVERSATION.CONVERSATIONS,
      token,
      {},
    ),
  searchConversations: (
    query: string,
    token: string | null,
    limit = 30,
  ): Promise<any> =>
    apiClient.get(
      endpoints.CONVERSATION.SEARCH_CONVERSATIONS(query, limit),
      token,
      {},
    ),
  shareConversation: (
    isPromptable: boolean,
    data: any,
    token: string | null,
  ): Promise<any> =>
    apiClient.post(
      endpoints.CONVERSATION.SHARE_CONVERSATION(isPromptable),
      data,
      token,
      {},
    ),
  getSharedConversation: (
    identifier: string,
    token: string | null,
  ): Promise<any> =>
    apiClient.get(
      endpoints.CONVERSATION.SHARED_CONVERSATION(identifier),
      token,
      {},
    ),
  delete: (id: string, data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.CONVERSATION.DELETE(id), data, token, {}),
  update: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.CONVERSATION.UPDATE, data, token, {}),
  chatCompletions: (
    data: any,
    agentApiKey: string,
    signal: AbortSignal,
  ): Promise<any> =>
    apiClient.post(
      endpoints.V1.CHAT_COMPLETIONS,
      data,
      null,
      { Authorization: `Bearer ${agentApiKey}` },
      signal,
    ),
};

export default conversationService;
