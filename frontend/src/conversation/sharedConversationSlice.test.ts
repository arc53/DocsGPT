import { configureStore } from '@reduxjs/toolkit';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const env = vi.hoisted(() => ({ streaming: 'true' }));
vi.mock('@/env', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/env')>()),
  envVar: (name: string) =>
    name === 'VITE_API_STREAMING' ? env.streaming : undefined,
}));
const handlers = vi.hoisted(() => ({
  handleFetchSharedAnswerStreaming: vi.fn(),
  handleFetchSharedAnswer: vi.fn(),
}));
vi.mock('./conversationHandlers', () => handlers);

import reducer, {
  addQuery,
  fetchSharedAnswer,
  raiseError,
  resetSharedConversation,
  setClientApiKey,
  setFetchedData,
  setIdentifier,
} from './sharedConversationSlice';

it('shows the slider values that went with a question', () => {
  const slider_values = [{ visual: 'Fee', label: 'Days', value: '12' }];
  const { queries } = reducer(
    undefined,
    setFetchedData({
      identifier: 'share-1',
      title: 'Fee',
      date: '',
      queries: [{ prompt: 'Why?', slider_values } as never],
    }),
  );
  expect(queries[0].sliderValues).toEqual(slider_values);
});

describe('shared chat curated errors', () => {
  const seeded = () => reducer(undefined, addQuery({ prompt: 'q' }));

  it('keeps the code and params of a curated error', () => {
    const next = reducer(
      seeded(),
      raiseError({
        index: 0,
        message: 'Too large.',
        code: 'context_length_exceeded',
        params: { needed_tokens: 300000, available_tokens: 200000 },
      }),
    );
    expect(next.queries[0].error).toBe('Too large.');
    expect(next.queries[0].errorCode).toBe('context_length_exceeded');
    expect(next.queries[0].errorParams).toEqual({
      needed_tokens: 300000,
      available_tokens: 200000,
    });
  });

  it('drops a stale code when a later error has none', () => {
    let state = reducer(
      seeded(),
      raiseError({ index: 0, message: 'x', code: 'server_error' }),
    );
    state = reducer(state, raiseError({ index: 0, message: 'raw' }));
    expect(state.queries[0].errorCode).toBeUndefined();
  });
});

describe('opening another share', () => {
  it('starts from an empty chat with no key', () => {
    let state = reducer(undefined, addQuery({ prompt: 'q' }));
    state = reducer(state, setClientApiKey('key-a'));
    state = reducer(state, resetSharedConversation());
    expect(state.queries).toEqual([]);
    expect(state.apiKey).toBeUndefined();
    expect(state.status).toBe('idle');
  });
});

describe('a shared turn that waits for a person', () => {
  it('reads the wait the share carries into the request the bubble shows', () => {
    const state = reducer(
      undefined,
      setFetchedData({
        identifier: 'share-1',
        title: 'Refund',
        date: '',
        queries: [
          { prompt: 'hello', response: 'hi' },
          {
            prompt: 'Refund INV-20418',
            response: '',
            person_request: {
              status: 'open',
              title: 'Approve refund',
              deadline: '2026-12-02T13:02:00Z',
            },
          } as never,
        ],
      }),
    );
    expect(state.queries[0].personRequest).toBeUndefined();
    expect(state.queries[1].personRequest).toEqual({
      status: 'open',
      title: 'Approve refund',
      deadline: '2026-12-02T13:02:00Z',
    });
    expect('person_request' in state.queries[1]).toBe(false);
  });
});

describe("the files of the shared chat's questions", () => {
  it.each([
    ['without ids', { fileName: 'plan.pdf' }],
    ['with ids from an older server', { id: 'att-1', fileName: 'plan.pdf' }],
  ])('are kept as names only (%s)', (_, file) => {
    const state = reducer(
      undefined,
      setFetchedData({
        identifier: 'share-1',
        title: 'Plan',
        date: '',
        queries: [
          { prompt: 'read it', response: 'ok', attachments: [file] },
          { prompt: 'and now', response: 'ok' },
        ],
      }),
    );
    expect(state.queries[0].attachments).toEqual([{ fileName: 'plan.pdf' }]);
    expect(state.queries[1]).not.toHaveProperty('attachments');
  });
});

describe('a visit to a promptable share', () => {
  const VISIT = 'c0ffee00-0000-4000-8000-000000000001';
  const OTHER = 'c0ffee00-0000-4000-8000-000000000002';
  const stream = handlers.handleFetchSharedAnswerStreaming;
  const plain = handlers.handleFetchSharedAnswer;

  /** One browser tab with the share open. */
  const tab = () => {
    const store = configureStore({
      reducer: {
        sharedConversation: reducer,
        preference: (state = {}) => state,
        upload: (state = { attachments: [] }) => state,
      },
    });
    const open = (id: string) => {
      store.dispatch(resetSharedConversation());
      store.dispatch(setIdentifier(id));
      store.dispatch(setClientApiKey('key'));
    };
    open('link-1');
    const ask = (question: string) => {
      store.dispatch(addQuery({ prompt: question }));
      return store.dispatch(fetchSharedAnswer({ question }) as never);
    };
    return {
      open,
      ask,
      state: () => store.getState().sharedConversation,
    };
  };

  type OnEvent = (event: { data: string }) => void;
  const answering =
    (...events: object[]) =>
    async (...args: unknown[]) =>
      events.forEach((event) =>
        (args.at(-1) as OnEvent)({ data: JSON.stringify(event) }),
      );

  beforeEach(() => {
    stream.mockReset();
    plain.mockReset();
    localStorage.clear();
  });

  it('sends the conversation its first answer named with the next question', async () => {
    stream.mockImplementation(
      answering(
        { type: 'answer', answer: 'hi' },
        { type: 'id', id: VISIT },
        { type: 'end' },
      ),
    );
    const visit = tab();
    await visit.ask('first');
    expect(stream.mock.calls[0].slice(2, 5)).toEqual(['key', 'link-1', null]);
    expect(visit.state().queries[0].response).toBe('hi');
    await visit.ask('second');
    expect(stream.mock.calls[1].slice(2, 5)).toEqual(['key', 'link-1', VISIT]);
  });

  it('keeps the conversation of a first question that failed', async () => {
    stream.mockImplementation(
      answering(
        { type: 'message_id', message_id: 'm1', conversation_id: VISIT },
        { type: 'error', error: 'broken' },
      ),
    );
    const visit = tab();
    await visit.ask('first');
    expect(visit.state().conversationId).toBe(VISIT);
  });

  it('takes no id for an answer the server did not store', async () => {
    stream.mockImplementation(answering({ type: 'id', id: 'None' }));
    const visit = tab();
    await visit.ask('first');
    expect(visit.state().conversationId).toBeNull();
  });

  it('is another conversation in another tab, and nothing is left in the browser', async () => {
    // Each spied on itself: the test setup replaces ``localStorage`` with a
    // plain object, which ``Storage.prototype`` knows nothing about.
    const writes = [localStorage, sessionStorage].map((storage) =>
      vi.spyOn(storage, 'setItem'),
    );
    const address = window.location.href;
    const [one, two] = [tab(), tab()];
    stream.mockImplementation(
      answering({ type: 'id', id: VISIT }, { type: 'end' }),
    );
    await one.ask('mine');
    stream.mockImplementation(
      answering({ type: 'id', id: OTHER }, { type: 'end' }),
    );
    await two.ask('yours');
    expect(one.state().conversationId).toBe(VISIT);
    expect(two.state().conversationId).toBe(OTHER);
    writes.forEach((write) => {
      expect(write).not.toHaveBeenCalled();
      write.mockRestore();
    });
    expect(window.location.href).toBe(address);
  });

  it('ends when another share opens, and the answer left behind changes nothing', async () => {
    let onEvent: OnEvent = () => {};
    let fail: (error: Error) => void = () => {};
    stream.mockImplementation((...args: unknown[]) => {
      onEvent = args.at(-1) as OnEvent;
      return new Promise((_, reject) => (fail = reject));
    });
    const visit = tab();
    const left = visit.ask('first');
    visit.open('link-2');
    onEvent({ data: JSON.stringify({ type: 'answer', answer: 'late' }) });
    onEvent({ data: JSON.stringify({ type: 'id', id: VISIT }) });
    fail(new Error('gone'));
    await left;
    expect(visit.state()).toMatchObject({
      identifier: 'link-2',
      conversationId: null,
      queries: [],
      status: 'idle',
    });
  });

  it('stores the conversation of an answer that was not streamed', async () => {
    env.streaming = 'false';
    vi.resetModules();
    const fresh = await import('./sharedConversationSlice');
    env.streaming = 'true';
    plain.mockResolvedValue({
      answer: 'hi',
      sources: [],
      conversationId: VISIT,
    });
    let state = fresh.default(undefined, fresh.setIdentifier('link-1'));
    state = fresh.default(state, fresh.setClientApiKey('key'));
    state = fresh.default(state, fresh.addQuery({ prompt: 'first' }));
    const root = () => ({
      sharedConversation: state,
      preference: {},
      upload: { attachments: [] },
    });
    const dispatch = (action: never) => {
      state = fresh.default(state, action);
      return action;
    };
    await fresh.fetchSharedAnswer({ question: 'first' })(
      dispatch as never,
      root as never,
      undefined,
    );
    expect(plain.mock.calls[0].slice(2, 5)).toEqual(['key', 'link-1', null]);
    expect(state.conversationId).toBe(VISIT);
    expect(state.queries[0].response).toBe('hi');
  });
});

it('loads only the shared chat, whatever an earlier version left in the browser', () => {
  localStorage.setItem('link-1', JSON.stringify([{ prompt: 'old' }]));
  const state = reducer(
    undefined,
    setFetchedData({
      identifier: 'link-1',
      title: 'Refund',
      date: '',
      queries: [{ prompt: 'hello', response: 'hi' }],
    }),
  );
  expect(state.queries.map((query) => query.prompt)).toEqual(['hello']);
  localStorage.clear();
});
