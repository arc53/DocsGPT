import { configureStore } from '@reduxjs/toolkit';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// The path without streaming is chosen when the slice module loads.
vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: 'false' };
});
const service = vi.hoisted(() => ({ answer: vi.fn() }));
vi.mock('../api/services/conversationService', () => ({ default: service }));

import reducer, {
  addQuery,
  fetchSharedAnswer,
  resetSharedConversation,
  setClientApiKey,
  setIdentifier,
} from './sharedConversationSlice';

const visit = () => {
  const store = configureStore({
    reducer: {
      sharedConversation: reducer,
      preference: (state = {}) => state,
      upload: (state = { attachments: [] }) => state,
    },
  });
  store.dispatch(setIdentifier('link-1'));
  store.dispatch(setClientApiKey('key'));
  return {
    ask: (question: string) => {
      store.dispatch(addQuery({ prompt: question }));
      return store.dispatch(fetchSharedAnswer({ question }) as never);
    },
    leave: () => store.dispatch(resetSharedConversation()),
    state: () => store.getState().sharedConversation,
  };
};

const refusal = (status: number, body: object) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

describe('an answer refused to a shared page that does not stream', () => {
  beforeEach(() => {
    service.answer.mockReset();
  });

  it.each(['share_link_not_found', 'conversation_not_found'])(
    'keeps the code %s, so the page can word it',
    async (code) => {
      service.answer.mockResolvedValue(refusal(404, { error: 'Gone.', code }));
      const page = visit();
      await page.ask('first');
      expect(page.state().status).toBe('failed');
      expect(page.state().queries[0]).toMatchObject({
        error: 'Gone.',
        errorCode: code,
      });
    },
  );

  it('shows the reason of a refusal without a code', async () => {
    service.answer.mockResolvedValue(
      refusal(429, { success: false, message: 'Exceeding usage limit' }),
    );
    const page = visit();
    await page.ask('first');
    expect(page.state().status).toBe('failed');
    expect(page.state().queries[0].error).toBe('Exceeding usage limit');
  });

  it('changes nothing once another share is open', async () => {
    let refuse: (response: Response) => void = () => {};
    service.answer.mockReturnValue(
      new Promise((resolve) => (refuse = resolve)),
    );
    const page = visit();
    const asked = page.ask('first');
    page.leave();
    refuse(refusal(404, { error: 'Gone.', code: 'share_link_not_found' }));
    await asked;
    expect(page.state()).toMatchObject({ status: 'idle', queries: [] });
  });

  it('fails the turn when the request never reached the server', async () => {
    service.answer.mockRejectedValue(new TypeError('Failed to fetch'));
    const page = visit();
    await page.ask('first');
    expect(page.state().status).toBe('failed');
    expect(page.state().queries[0].error).toBe('Something went wrong');
  });
});
