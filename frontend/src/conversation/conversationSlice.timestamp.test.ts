import { describe, expect, it, vi } from 'vitest';

// The streaming path is chosen when the slice module loads.
vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: 'true' };
});

vi.mock('./conversationHandlers', () => ({
  handleFetchAnswer: vi.fn(),
  handleFetchAnswerSteaming: vi.fn(),
  handleSubmitToolActions: vi.fn(),
  handleV1ChatCompletionStreaming: vi.fn(),
}));

import { configureStore } from '@reduxjs/toolkit';

import uploadReducer from '../upload/uploadSlice';
import { handleFetchAnswerSteaming } from './conversationHandlers';
import reducer, {
  addQuery,
  fetchAnswer,
  resendQuery,
  setConversation,
} from './conversationSlice';

const preference = {
  token: 'tok',
  selectedDocs: [],
  prompt: { id: 'default' },
  selectedAgent: null,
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

// The answer's timestamp is what a citation compares its document's index
// time with ("indexed after this answer").
describe("an answer's timestamp", () => {
  it('a live answer takes the saved one from its message_id event', async () => {
    vi.mocked(handleFetchAnswerSteaming).mockImplementation(
      async (_q, _signal, _token, _docs, _conv, _prompt, onEvent) => {
        onEvent(
          event({
            type: 'message_id',
            message_id: 'm-1',
            conversation_id: 'c-1',
            request_id: 'r-1',
            timestamp: '2026-12-01T10:00:00+00:00',
          }),
        );
        onEvent(event({ type: 'answer', answer: 'Done' }));
        onEvent(event({ type: 'end' }));
        return undefined as never;
      },
    );
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'q' }));

    await store.dispatch(fetchAnswer({ question: 'q' }));

    expect(store.getState().conversation.queries[0].timestamp).toBe(
      '2026-12-01T10:00:00+00:00',
    );
  });

  it('a resent turn drops the old answer’s', () => {
    let state = reducer(
      undefined,
      setConversation([
        { prompt: 'p', response: 'r', timestamp: '2026-11-01T10:00:00' },
      ]),
    );
    state = reducer(state, resendQuery({ index: 0, prompt: 'p2' }));
    expect(state.queries[0].timestamp).toBeUndefined();
  });
});
