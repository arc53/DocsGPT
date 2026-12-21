import { configureStore } from '@reduxjs/toolkit';
import { afterEach, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: 'true' };
});

vi.mock('i18next', () => ({
  default: {
    t: (key: string, args?: { question?: string }) =>
      [key, args?.question].join(' '),
  },
}));

import conversationService from '../api/services/conversationService';
import uploadReducer from '../upload/uploadSlice';
import reducer, {
  addQuery,
  fetchAnswer,
  setConversation,
  setConversationId,
} from './conversationSlice';

const deadline = '2099-06-01T10:11:12.123456+00:00';

function makeStore() {
  const store = configureStore({
    reducer: {
      conversation: reducer,
      upload: uploadReducer,
      preference: () => ({ token: 'tok', prompt: { id: 'default' } }),
    },
  });
  store.dispatch(setConversationId('chat'));
  return store;
}

afterEach(() => {
  vi.restoreAllMocks();
});

it('sends the exact confirmed deadline only on the intended /stream request', async () => {
  vi.spyOn(conversationService, 'getConversations').mockImplementation(
    async () => Response.json([]),
  );
  const stream = vi
    .spyOn(conversationService, 'answerStream')
    .mockImplementation(
      async () =>
        new Response('data: {"type":"end"}\n\n', {
          headers: { 'Content-Type': 'text/event-stream' },
        }),
    );
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'Edited' }));
  await store.dispatch(
    fetchAnswer({
      question: 'Edited',
      indx: 0,
      attachmentIds: ['file'],
      skipPauseExpiresAt: deadline,
    }),
  );
  expect(stream.mock.calls[0][0]).toMatchObject({
    conversation_id: 'chat',
    question: 'Edited',
    index: 0,
    attachments: ['file'],
    skip_pause_expires_at: deadline,
  });
  store.dispatch(addQuery({ prompt: 'Next' }));
  await store.dispatch(fetchAnswer({ question: 'Next' }));
  expect(stream.mock.calls[1][0]).not.toHaveProperty('skip_pause_expires_at');
});

const refuseSkip = () =>
  vi
    .spyOn(conversationService, 'answerStream')
    .mockResolvedValue(
      new Response(
        'data: {"type":"error","error":"This request is no longer pending.","code":"tool_call_not_pending"}\n\n',
        { status: 409, headers: { 'Content-Type': 'text/event-stream' } },
      ),
    );

it('replaces the rejected send with the successor pause and shows the unsent text', async () => {
  const stream = refuseSkip();
  const store = makeStore();
  const call = {
    tool_name: 'api',
    action_name: 'send',
    call_id: 'reused',
    arguments: {},
    status: 'awaiting_approval' as const,
    expires_at: deadline,
  };
  const paused = { prompt: 'Original', tool_calls: [call] };
  const successor = { ...call, expires_at: '2099-06-01T10:11:12.123457+00:00' };
  vi.spyOn(conversationService, 'getConversation').mockResolvedValue(
    Response.json({
      queries: [{ ...paused, tool_calls: [successor], status: 'complete' }],
    }),
  );
  store.dispatch(setConversation([paused]));
  store.dispatch(addQuery({ prompt: 'Unsent' }));
  await store.dispatch(
    fetchAnswer({ question: 'Unsent', skipPauseExpiresAt: deadline }),
  );
  expect(stream).toHaveBeenCalledTimes(1);
  expect(store.getState().conversation).toMatchObject({
    status: 'idle',
    queries: [
      {
        prompt: 'Original',
        tool_calls: [successor],
        notice: expect.stringContaining('Unsent'),
      },
    ],
  });
});

it('leaves another chat alone when it opens during a rejected edit’s reload', async () => {
  refuseSkip();
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'Edited' }));
  vi.spyOn(conversationService, 'getConversation').mockImplementation(
    async () => {
      store.dispatch(setConversationId('other'));
      store.dispatch(setConversation([{ prompt: 'Other' }]));
      return Response.json({ queries: [{ prompt: 'Original' }] });
    },
  );
  await store.dispatch(
    fetchAnswer({ question: 'Edited', indx: 0, skipPauseExpiresAt: deadline }),
  );
  expect(store.getState().conversation.queries).toEqual([{ prompt: 'Other' }]);
});

it('does not mark a replacement row with a late rejection of the old send', async () => {
  refuseSkip();
  const load = vi
    .spyOn(conversationService, 'getConversation')
    .mockResolvedValue(Response.json({ queries: [] }));
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'Unsent' }));
  const send = store.dispatch(
    fetchAnswer({ question: 'Unsent', skipPauseExpiresAt: deadline }),
  );
  store.dispatch(setConversation([{ prompt: 'Newer snapshot' }]));
  await send;
  expect(load).not.toHaveBeenCalled();
  expect(store.getState().conversation.queries).toEqual([
    { prompt: 'Newer snapshot' },
  ]);
});
