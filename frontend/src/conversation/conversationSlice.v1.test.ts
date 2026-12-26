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

import uploadReducer from '../upload/uploadSlice';
import { handleV1ChatCompletionStreaming } from './conversationHandlers';
import reducer, { addQuery, fetchAnswer } from './conversationSlice';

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

describe('answerQuestion over /v1', () => {
  it('keeps the events after the id of a new chat, so the stored result ref lands', async () => {
    // As translateV1ChunkToInternalEvents emits a new chat's stream.
    vi.mocked(handleV1ChatCompletionStreaming).mockImplementation(
      async (_q, _signal, _key, _history, onEvent) => {
        onEvent(event({ type: 'id', id: 'conv-new' }));
        onEvent(event({ type: 'tool_call', data: call }));
        onEvent(event({ type: 'answer', answer: 'Done.' }));
        onEvent(
          event({
            type: 'tool_calls',
            tool_calls: [{ ...call, result_ref: 'res-20261220-0123456789ab' }],
          }),
        );
        onEvent(event({ type: 'end' }));
        return { answer: '', query: '', result: '', sources: [] } as never;
      },
    );
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'List the items' }));

    await store.dispatch(fetchAnswer({ question: 'List the items' }));

    const { status, conversationId, queries } = store.getState().conversation;
    expect(conversationId).toBe('conv-new');
    expect(queries[0].tool_calls?.[0].result_ref).toBe(
      'res-20261220-0123456789ab',
    );
    expect(status).toBe('idle');
  });
});
