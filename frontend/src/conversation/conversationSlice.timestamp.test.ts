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

it('merges the saved deadline from the live pause by call id without replacing the streamed cards', async () => {
  const expires_at = '2027-03-11T14:32:00Z';
  const call = {
    call_id: 'a',
    tool_name: 'api_tool',
    action_name: 'send',
    arguments: { text: 'Hello' },
    status: 'awaiting_approval',
  };
  vi.mocked(handleFetchAnswerSteaming).mockImplementation(
    async (_q, _signal, _token, _docs, _conv, _prompt, onEvent) => {
      onEvent(event({ type: 'tool_call', data: call }));
      onEvent(
        event({
          type: 'tool_call',
          data: { ...call, call_id: 'b', status: 'completed' },
        }),
      );
      onEvent(
        event({
          type: 'tool_calls_pending',
          data: { pending_tool_calls: [{ call_id: 'a', expires_at }] },
        }),
      );
      return undefined as never;
    },
  );
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'q' }));
  await store.dispatch(fetchAnswer({ question: 'q' }));
  const turn = store.getState().conversation.queries[0];
  expect(turn.tool_calls).toEqual([
    { ...call, expires_at },
    { ...call, call_id: 'b', status: 'completed' },
  ]);
  expect(turn.segments).toHaveLength(2);
});

it('knows that a visual is being written until the next event', async () => {
  const store = makeStore();
  const drawing: unknown[] = [];
  vi.mocked(handleFetchAnswerSteaming).mockImplementation(
    async (_q, _signal, _token, _docs, _conv, _prompt, onEvent) => {
      for (const data of [
        { type: 'answer', answer: 'By month:' },
        { type: 'tool_call_started', data: { tool_name: 'todo_list' } },
        { type: 'tool_call_started', data: { tool_name: 'show_visual' } },
        { type: 'tool_call', data: { call_id: 'v', tool_name: 'show_visual' } },
      ]) {
        onEvent(event(data));
        drawing.push(store.getState().conversation.queries[0].drawingVisual);
      }
      return undefined as never;
    },
  );
  store.dispatch(addQuery({ prompt: 'q' }));
  await store.dispatch(fetchAnswer({ question: 'q' }));
  expect(drawing.map(Boolean)).toEqual([false, false, true, false]);
  expect(store.getState().conversation.queries[0].response).toBe('By month:');
});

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
