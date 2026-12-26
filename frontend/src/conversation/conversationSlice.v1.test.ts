import { describe, expect, it, vi } from 'vitest';

// The /v1 path is chosen when the slice module loads.
vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = {
    VITE_API_STREAMING: 'true',
    VITE_USE_V1_API: 'true',
  };
});

vi.mock('./conversationHandlers', () => ({
  handleFetchAnswer: vi.fn(),
  handleFetchAnswerSteaming: vi.fn(),
  handleSubmitToolActions: vi.fn(),
  handleV1ChatCompletionStreaming: vi.fn(),
}));

// The end of a stream refreshes the sidebar list.
vi.mock('../preferences/preferenceApi', () => ({
  getConversations: vi.fn().mockResolvedValue({ data: null, loading: false }),
}));

import { configureStore } from '@reduxjs/toolkit';
import type { MockedFunction } from 'vitest';

import uploadReducer from '../upload/uploadSlice';
import { handleV1ChatCompletionStreaming } from './conversationHandlers';
import reducer, {
  addQuery,
  fetchAnswer,
  setConversationId,
} from './conversationSlice';

const preference = {
  token: 'tok',
  selectedDocs: [],
  prompt: { id: 'default' },
  selectedAgent: { id: 'agent-1', key: 'agent-key' },
  selectedModel: null,
};

const makeStore = () =>
  configureStore({
    reducer: {
      conversation: reducer,
      upload: uploadReducer,
      preference: () => preference,
    },
  });

const event = (data: object) =>
  new MessageEvent('message', { data: JSON.stringify(data) });

const call = {
  tool_name: 'api_tool',
  action_name: 'list_items',
  call_id: 'c1',
  arguments: {},
  status: 'completed',
};

type Stream = MockedFunction<typeof handleV1ChatCompletionStreaming>;

/** A turn as translateV1ChunkToInternalEvents emits it: an optional new id, a stored result, the end. */
function turn(
  stream: Stream,
  ref: string,
  newId?: string,
  afterId?: () => void,
) {
  stream.mockImplementationOnce(
    async (_q, _signal, _key, _history, onEvent) => {
      if (newId) onEvent(event({ type: 'id', id: newId }));
      afterId?.();
      onEvent(event({ type: 'tool_call', data: call }));
      onEvent(event({ type: 'answer', answer: 'Done.' }));
      onEvent(
        event({
          type: 'tool_calls',
          tool_calls: [{ ...call, result_ref: ref }],
        }),
      );
      onEvent(event({ type: 'end' }));
      return { answer: '', query: '', result: '', sources: [] } as never;
    },
  );
}

const REF_A = 'res-20261220-0123456789ab';
const REF_B = 'res-20261220-ba9876543210';

describe('answerQuestion over /v1', () => {
  it('keeps the events after the id of a new chat, so the stored result ref lands', async () => {
    const store = makeStore();
    let statusAfterId: string | undefined;
    turn(
      vi.mocked(handleV1ChatCompletionStreaming),
      REF_A,
      'conv-new',
      () => (statusAfterId = store.getState().conversation.status),
    );
    store.dispatch(addQuery({ prompt: 'List the items' }));

    await store.dispatch(fetchAnswer({ question: 'List the items' }));

    // The id must not end the turn: later events are still the stream's.
    expect(statusAfterId).toBe('loading');
    const { status, conversationId, queries } = store.getState().conversation;
    expect(conversationId).toBe('conv-new');
    expect(queries[0].tool_calls?.[0].result_ref).toBe(REF_A);
    expect(status).toBe('idle');
  });

  it('asks the next question in the conversation the first one started', async () => {
    const stream = vi.mocked(handleV1ChatCompletionStreaming);
    stream.mockReset();
    turn(stream, REF_A, 'conv-a');
    // Were the second question to start a conversation of its own, its result
    // would be stored there while the tool step downloads from conv-a.
    turn(stream, REF_B);
    const store = makeStore();

    store.dispatch(addQuery({ prompt: 'List the items' }));
    await store.dispatch(fetchAnswer({ question: 'List the items' }));
    store.dispatch(addQuery({ prompt: 'And the archived ones?' }));
    await store.dispatch(fetchAnswer({ question: 'And the archived ones?' }));

    expect(stream.mock.calls[0][7]).toBeUndefined();
    expect(stream.mock.calls[1][7]).toBe('conv-a');
    const { conversationId, queries } = store.getState().conversation;
    expect(conversationId).toBe('conv-a');
    expect(queries.map((q) => q.tool_calls?.[0].result_ref)).toEqual([
      REF_A,
      REF_B,
    ]);
  });

  it('does not name a conversation /v1 did not start for this agent', async () => {
    const stream = vi.mocked(handleV1ChatCompletionStreaming);
    stream.mockReset();
    turn(stream, REF_A);
    const store = makeStore();
    store.dispatch(setConversationId('conv-from-stream'));

    store.dispatch(addQuery({ prompt: 'List the items' }));
    await store.dispatch(fetchAnswer({ question: 'List the items' }));

    expect(stream.mock.calls[0][7]).toBeUndefined();
  });
});
