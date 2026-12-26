import apiClient from '../client';
import endpoints from '../endpoints';

/** The browser's IANA time zone, or undefined when it names none. */
const browserTimeZone = (): string | undefined => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined;
  } catch {
    return undefined;
  }
};

/**
 * An answer request with the browser's time zone: the prompt's
 * `{{ system.local_date }}` and `{{ system.local_time }}` read it.
 */
const withTimeZone = <T extends object>(data: T): T & { timezone?: string } => {
  const timezone = browserTimeZone();
  return timezone ? { ...data, timezone } : data;
};

/**
 * A /v1 chat completion with the browser's time zone, as `docsgpt.timezone`
 * next to the request's other `docsgpt` fields.
 */
const withV1TimeZone = <T extends { docsgpt?: object }>(data: T): T => {
  const timezone = browserTimeZone();
  return timezone ? { ...data, docsgpt: { ...data.docsgpt, timezone } } : data;
};

const conversationService = {
  answer: (
    data: any,
    token: string | null,
    signal: AbortSignal,
    headers: Record<string, string> = {},
  ): Promise<any> =>
    apiClient.post(
      endpoints.CONVERSATION.ANSWER,
      withTimeZone(data),
      token,
      headers,
      signal,
    ),
  answerStream: (
    data: any,
    token: string | null,
    signal: AbortSignal,
    headers: Record<string, string> = {},
  ): Promise<any> =>
    apiClient.post(
      endpoints.CONVERSATION.ANSWER_STREAMING,
      withTimeZone(data),
      token,
      headers,
      signal,
    ),
  feedback: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.CONVERSATION.FEEDBACK, data, token, {}),
  getConversation: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.CONVERSATION.CONVERSATION(id), token, {}),
  /** The whole result of a tool call too large for the model's context. */
  getToolResult: (
    conversationId: string,
    ref: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(
      endpoints.CONVERSATION.CONVERSATION_TOOL_RESULT(conversationId, ref),
      token,
      {},
    ),
  tailMessage: (messageId: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.CONVERSATION.MESSAGE_TAIL(messageId), token, {}),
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
  getShareLinks: (conversationId: string, token: string | null): Promise<any> =>
    apiClient.get(
      endpoints.CONVERSATION.SHARE_LINKS(conversationId),
      token,
      {},
    ),
  revokeShareLink: (identifier: string, token: string | null): Promise<any> =>
    apiClient.delete(endpoints.CONVERSATION.SHARE_LINK(identifier), token),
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
      withV1TimeZone(data),
      null,
      { Authorization: `Bearer ${agentApiKey}` },
      signal,
    ),
};

export default conversationService;
