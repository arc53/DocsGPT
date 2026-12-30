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
import {
  attachmentsForDraft,
  composerDraftKey,
} from '../components/message-input/composerDraft';
import uploadReducer, {
  addAttachment,
  clearAttachments,
} from '../upload/uploadSlice';
import reducer, {
  addQuery,
  fetchAnswer,
  setConversation,
  setConversationId,
} from './conversationSlice';

const deadline = '2099-06-01T10:11:12.123456+00:00';
const draftKey = composerDraftKey({ token: 'tok', conversationId: 'chat' });
const file = {
  id: 'report',
  attachmentId: 'report',
  fileName: 'report.pdf',
  taskId: 'task',
  status: 'completed' as const,
  progress: 100,
  token_count: 42,
  draftKey,
};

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

it('restores the rejected files and unsent text alongside the successor pause', async () => {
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
  const sheet = {
    ...file,
    id: 'sheet',
    attachmentId: 'sheet',
    fileName: 'a.csv',
  };
  store.dispatch(addAttachment(file));
  store.dispatch(addAttachment(sheet));
  store.dispatch(addQuery({ prompt: 'Unsent', attachments: [file, sheet] }));
  const onRefused = vi.fn();
  const send = store.dispatch(
    fetchAnswer({
      question: 'Unsent',
      attachmentIds: [file.id, sheet.id],
      skipPauseExpiresAt: deadline,
      onRefused,
    }),
  );
  // Conversation clears the submitted files before the response arrives.
  store.dispatch(clearAttachments());
  const newer = { ...sheet, taskId: 'reselected' };
  const uploading = {
    ...file,
    id: 'next',
    attachmentId: undefined,
    status: 'uploading' as const,
  };
  store.dispatch(addAttachment(newer));
  store.dispatch(addAttachment(uploading));
  await send;
  expect(onRefused).toHaveBeenCalledTimes(1);
  expect(stream).toHaveBeenCalledTimes(1);
  expect(
    attachmentsForDraft(store.getState().upload.attachments, draftKey),
  ).toEqual([newer, uploading, file]);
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

it('keeps a rejected upload available even if the chat cannot reload', async () => {
  const stream = refuseSkip();
  const store = makeStore();
  vi.spyOn(conversationService, 'getConversation').mockResolvedValue(
    new Response(null, { status: 503 }),
  );
  store.dispatch(addAttachment(file));
  store.dispatch(addQuery({ prompt: 'Unsent' }));
  await store.dispatch(
    fetchAnswer({ question: 'Unsent', skipPauseExpiresAt: deadline }),
  );
  expect(stream).toHaveBeenCalledTimes(1);
  expect(store.getState().upload.attachments).toEqual([file]);
  expect(store.getState().conversation.queries[0].errorCode).toBe(
    'tool_call_not_pending',
  );
});

it('leaves another chat alone when it opens during a rejected edit’s reload', async () => {
  refuseSkip();
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'Edited' }));
  store.dispatch(addAttachment(file));
  vi.spyOn(conversationService, 'getConversation').mockImplementation(
    async () => {
      store.dispatch(setConversationId('other'));
      store.dispatch(setConversation([{ prompt: 'Other' }]));
      return Response.json({ queries: [{ prompt: 'Original' }] });
    },
  );
  const send = store.dispatch(
    fetchAnswer({
      question: 'Edited',
      indx: 0,
      attachmentIds: [file.id],
      skipPauseExpiresAt: deadline,
    }),
  );
  // Removing a composer selection must not be undone by an edit of a saved turn.
  store.dispatch(clearAttachments());
  await send;
  expect(store.getState().upload.attachments).toEqual([]);
  expect(store.getState().conversation.queries).toEqual([{ prompt: 'Other' }]);
});

it('does not mark a replacement row with a late rejection of the old send', async () => {
  refuseSkip();
  const load = vi
    .spyOn(conversationService, 'getConversation')
    .mockResolvedValue(Response.json({ queries: [] }));
  const store = makeStore();
  store.dispatch(addQuery({ prompt: 'Unsent' }));
  store.dispatch(addAttachment(file));
  const onRefused = vi.fn();
  const send = store.dispatch(
    fetchAnswer({
      question: 'Unsent',
      skipPauseExpiresAt: deadline,
      onRefused,
    }),
  );
  store.dispatch(setConversation([{ prompt: 'Newer snapshot' }]));
  await send;
  expect(onRefused).not.toHaveBeenCalled();
  expect(load).not.toHaveBeenCalled();
  expect(store.getState().upload.attachments).toEqual([]);
  expect(store.getState().conversation.queries).toEqual([
    { prompt: 'Newer snapshot' },
  ]);
});
