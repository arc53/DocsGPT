import { describe, expect, it } from 'vitest';

import reducer, {
  addQuery,
  raiseError,
  resetSharedConversation,
  setClientApiKey,
  setFetchedData,
} from './sharedConversationSlice';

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
