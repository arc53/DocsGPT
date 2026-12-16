import apiClient from '../client';
import endpoints from '../endpoints';

/**
 * How long "Steer now" waits for the server to take an instruction before it
 * gives up on learning the outcome. The composer's in-flight guard waits on
 * this request, so it must settle even when the connection stalls.
 */
export const STEER_REQUEST_TIMEOUT_MS = 10_000;

/**
 * A steer refusal, read under the same deadline as the request. ``code`` is
 * the backend's stable refusal code; ``reason`` is only a fallback for a
 * server that predates it.
 */
export type SteerRefusal = {
  ok: false;
  code?: string;
  reason?: string;
};

const timedOut = () =>
  Object.assign(new Error('Steering request timed out.'), {
    name: 'AbortError',
  });

const refusalFromBody = (body: any): SteerRefusal => {
  const code = typeof body?.code === 'string' ? body.code : undefined;
  const reason =
    typeof body?.message === 'string'
      ? body.message
      : typeof body?.error === 'string'
        ? body.error
        : undefined;
  return {
    ok: false,
    ...(code ? { code } : {}),
    ...(reason ? { reason } : {}),
  };
};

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
  steerMessage: async (
    messageId: string,
    instruction: string,
    token: string | null,
    steeringId?: string,
  ): Promise<Response | SteerRefusal> => {
    // A deadline-bound abort settles a stalled request, so the composer's
    // in-flight guard is released and the user learns the acceptance is
    // unknown instead of waiting forever.
    const controller = new AbortController();
    const deadline = setTimeout(
      () => controller.abort(),
      STEER_REQUEST_TIMEOUT_MS,
    );
    try {
      const response = await apiClient.post(
        endpoints.CONVERSATION.MESSAGE_STEER(messageId),
        { instruction, steering_id: steeringId },
        token,
        {},
        controller.signal,
      );
      // Acceptance has nothing further to read: report it at once.
      if (!response || response.ok) return response;
      // A server or proxy error can arrive after acceptance committed. Keep
      // the instruction's ID for a retry, as when the deadline passes.
      if (response.status >= 500) throw timedOut();
      // Any other refusal (a 409, a 429) already said the instruction was
      // not taken. The deadline stays armed while its body is read: the
      // request has not fully settled at its headers, and a stalled body
      // must not hold the composer's in-flight guard open.
      const aborted = new Promise<never>((_resolve, reject) => {
        if (controller.signal.aborted) {
          reject(timedOut());
          return;
        }
        controller.signal.addEventListener('abort', () => reject(timedOut()), {
          once: true,
        });
      });
      aborted.catch(() => {}); // Handled by the race below as well.
      try {
        return refusalFromBody(
          await Promise.race([response.json?.(), aborted]),
        );
      } catch {
        // The headers already said the answer refused the instruction; a body
        // cut off by the deadline leaves that refusal standing. Acceptance is
        // unknown only when the deadline hits before a definite answer.
        return { ok: false };
      }
    } finally {
      clearTimeout(deadline);
    }
  },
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
