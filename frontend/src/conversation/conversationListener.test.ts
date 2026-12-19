import { configureStore } from '@reduxjs/toolkit';
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
  type Mock,
} from 'vitest';

import conversationService from '../api/services/conversationService';
import activityService from '../api/services/activityService';
import {
  sseEventReceived,
  type SSEEvent,
} from '../notifications/notificationsSlice';
import * as preferenceApi from '../preferences/preferenceApi';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import { type Preference, prefSlice } from '../preferences/preferenceSlice';
import { type ConversationState } from './conversationModels';
import {
  handleFetchAnswer,
  handleFetchAnswerSteaming,
  handleSubmitToolActions,
} from './conversationHandlers';
import {
  conversationListenerMiddleware,
  conversationSlice,
  fetchAnswer,
  loadConversation,
  queueMessage,
  queueUnappliedSteering,
  selectQueuedMessages,
  sendQueuedMessage,
  stopAnswer,
  submitToolActions,
  steerAnswer,
  setConversation,
  tailInFlightMessage,
} from './conversationSlice';

vi.mock('./conversationHandlers', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./conversationHandlers')>()),
  handleFetchAnswer: vi.fn(),
  handleFetchAnswerSteaming: vi.fn(),
  handleSubmitToolActions: vi.fn(),
}));

vi.mock('../api/services/conversationService', () => ({
  default: {
    getConversation: vi.fn(),
    tailMessage: vi.fn(),
    getConversations: vi.fn(),
    answer: vi.fn(),
    answerStream: vi.fn(),
    steerMessage: vi.fn(),
    search: vi.fn(),
    feedback: vi.fn(),
    shareConversation: vi.fn(),
  },
}));

const attention = vi.hoisted(() => ({ attended: true }));
vi.mock('../backgroundJobs/usePageVisible', () => ({
  isPageAttended: () => attention.attended,
}));

vi.mock('../preferences/preferenceApi', async () => {
  const actual = await vi.importActual<typeof preferenceApi>(
    '../preferences/preferenceApi',
  );
  return { ...actual, getConversations: vi.fn() };
});

describe('Ask next queue', () => {
  beforeEach(() => {
    vi.mocked(handleFetchAnswer).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: [],
      loading: false,
    });
  });

  it('keeps queued messages in their original conversation when switching', async () => {
    const store = makeStore('conv-a', 'loading');
    store.dispatch(queueMessage({ id: 'q1', text: 'first' }));
    store.dispatch(
      conversationSlice.actions.updateConversationId({
        query: { conversationId: 'conv-b' },
      }),
    );
    expect(selectQueuedMessages(store.getState() as never)).toEqual([]);
    store.dispatch(
      conversationSlice.actions.updateConversationId({
        query: { conversationId: 'conv-a' },
      }),
    );
    expect(selectQueuedMessages(store.getState() as never)).toEqual([
      { id: 'q1', text: 'first', scope: 'conv-a' },
    ]);
  });

  it('keeps the outcome of accepted steering visible when a turn ends', () => {
    const store = makeStore('conv-a', 'loading');
    store.dispatch(
      conversationSlice.actions.addSteeringNote({ id: 's1', text: 'use blue' }),
    );
    store.dispatch(
      conversationSlice.actions.markSteeringNotApplied({ id: 's1' }),
    );
    store.dispatch(conversationSlice.actions.answerCompleted());
    expect(store.getState().conversation.steering).toEqual([
      { id: 's1', text: 'use blue', applied: false, outcome: 'not_applied' },
    ]);
  });

  it('does not send a queued message into a chat opened before its drain', async () => {
    const store = makeStore('conv-a', 'loading');
    store.dispatch(queueMessage({ id: 'q1', text: 'first' }));
    store.dispatch(conversationSlice.actions.answerCompleted());
    store.dispatch(
      conversationSlice.actions.updateConversationId({
        query: { conversationId: 'conv-b' },
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(handleFetchAnswer).not.toHaveBeenCalled();
    expect(store.getState().conversation.queuedMessages).toEqual([
      { id: 'q1', text: 'first', scope: 'conv-a' },
    ]);
  });

  it('drains two messages in order after successive completions', async () => {
    vi.mocked(handleFetchAnswer).mockResolvedValue({
      answer: 'done',
      thought: '',
      sources: [],
      toolCalls: [],
      conversationId: 'conv-a',
    } as never);
    const store = makeStore('conv-a', 'loading');
    store.dispatch(queueMessage({ id: 'q1', text: 'first' }));
    store.dispatch(queueMessage({ id: 'q2', text: 'second' }));
    store.dispatch(conversationSlice.actions.answerCompleted());
    await vi.waitFor(() => expect(handleFetchAnswer).toHaveBeenCalledTimes(2));
    expect(
      store.getState().conversation.queries.map((query) => query.prompt),
    ).toEqual(['first', 'second']);
    expect(selectQueuedMessages(store.getState() as never)).toEqual([]);
  });

  it('sends a queued message only once on rapid manual actions', async () => {
    vi.mocked(handleFetchAnswer).mockResolvedValue({
      answer: 'done',
      thought: '',
      sources: [],
      toolCalls: [],
      conversationId: 'conv-a',
    } as never);
    const store = makeStore('conv-a');
    store.dispatch(queueMessage({ id: 'q1', text: 'first' }));
    const first = store.dispatch(
      sendQueuedMessage({ id: 'q1', scope: 'conv-a' }),
    );
    const second = store.dispatch(
      sendQueuedMessage({ id: 'q1', scope: 'conv-a' }),
    );
    await Promise.all([first, second]);
    expect(handleFetchAnswer).toHaveBeenCalledTimes(1);
    expect(store.getState().conversation.queries).toHaveLength(1);
  });

  it('holds an edited head until save and sends the latest text', async () => {
    const store = makeStore('conv-edit', 'loading');
    store.dispatch(queueMessage({ id: 'q1', text: 'old' }));
    store.dispatch(
      conversationSlice.actions.setQueuedMessageEditing({
        id: 'q1',
        editing: true,
      }),
    );
    store.dispatch(conversationSlice.actions.answerCompleted());
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(handleFetchAnswer).not.toHaveBeenCalled();
    store.dispatch(
      conversationSlice.actions.updateQueuedMessage({
        id: 'q1',
        text: 'updated',
      }),
    );
    store.dispatch(
      conversationSlice.actions.setQueuedMessageEditing({
        id: 'q1',
        editing: false,
      }),
    );
    await vi.waitFor(() => expect(handleFetchAnswer).toHaveBeenCalledTimes(1));
    expect(store.getState().conversation.queries[0].prompt).toBe('updated');
  });

  it('honors a removal before the completion drain', async () => {
    const store = makeStore('conv-remove', 'loading');
    store.dispatch(queueMessage({ id: 'q1', text: 'remove this' }));
    store.dispatch(conversationSlice.actions.answerCompleted());
    store.dispatch(conversationSlice.actions.removeQueuedMessage('q1'));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(handleFetchAnswer).not.toHaveBeenCalled();
    expect(store.getState().conversation.queuedMessages).toEqual([]);
  });

  it('keeps an accepted note visible when its POST finishes after completion', async () => {
    const store = makeStore('conv-steer', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    let accept: ((response: Response) => void) | undefined;
    vi.mocked(conversationService.steerMessage).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = resolve;
        }),
    );
    const request = store.dispatch(steerAnswer({ instruction: 'use blue' }));
    store.dispatch(
      conversationSlice.actions.setStatus('awaiting_tool_actions'),
    );
    expect(store.getState().conversation.status).toBe('awaiting_tool_actions');
    store.dispatch(conversationSlice.actions.answerCompleted());
    accept!(new Response(null, { status: 202 }));
    await request;
    expect(store.getState().conversation.steering).toEqual([
      expect.objectContaining({
        text: 'use blue',
        applied: false,
        outcome: 'unconfirmed',
      }),
    ]);
  });

  it('marks an unsettled instruction unconfirmed when a turn pauses', () => {
    const store = makeStore('conv-pause', 'loading');
    store.dispatch(
      conversationSlice.actions.addSteeringNote({ id: 's1', text: 'use blue' }),
    );
    store.dispatch(
      conversationSlice.actions.setStatus('awaiting_tool_actions'),
    );
    expect(store.getState().conversation.steering).toEqual([
      { id: 's1', text: 'use blue', applied: false, outcome: 'unconfirmed' },
    ]);
  });

  it('returns a steering refusal and records no note', async () => {
    const store = makeStore('conv-refuse', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    vi.mocked(conversationService.steerMessage).mockResolvedValueOnce({
      ok: false,
      code: 'steering_queue_full',
      reason: 'The steering queue is full.',
    });
    const result = await store.dispatch(
      steerAnswer({ instruction: 'use blue' }),
    );
    expect(result.payload).toEqual({
      accepted: false,
      code: 'steering_queue_full',
    });
    expect(store.getState().conversation.steering).toEqual([]);
  });

  it('drops a refusal code the composer does not know', async () => {
    const store = makeStore('conv-refuse-unknown', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    vi.mocked(conversationService.steerMessage).mockResolvedValueOnce({
      ok: false,
      code: 'something_new',
    });
    const result = await store.dispatch(
      steerAnswer({ instruction: 'use blue' }),
    );
    expect(result.payload).toEqual({ accepted: false });
  });

  it('reuses the steering ID after an unconfirmed persistence response', async () => {
    const store = makeStore('conv-steer-retry', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    const steer = vi.mocked(conversationService.steerMessage);
    steer.mockResolvedValueOnce({ ok: false, code: 'steering_unavailable' });
    const first = await store.dispatch(
      steerAnswer({ instruction: 'use blue' }),
    );
    const id = steer.mock.lastCall?.[3];
    expect(first.payload).toMatchObject({ unknown: true });
    expect(id).toBeTruthy();
    steer.mockResolvedValueOnce(new Response(null, { status: 202 }));
    await store.dispatch(steerAnswer({ instruction: 'use blue' }));
    expect(steer.mock.lastCall?.[3]).toBe(id);
    expect(store.getState().conversation.steering).toHaveLength(1);
  });

  it('reports an unknown acceptance when the steer request stalls', async () => {
    const store = makeStore('conv-steer-timeout', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    vi.mocked(conversationService.steerMessage).mockRejectedValueOnce(
      Object.assign(new Error('aborted'), { name: 'AbortError' }),
    );
    const result = await store.dispatch(
      steerAnswer({ instruction: 'use blue' }),
    );
    expect(result.payload).toEqual({ accepted: false, unknown: true });
    expect(store.getState().conversation.steering).toEqual([
      expect.objectContaining({
        text: 'use blue',
        outcome: 'unconfirmed',
      }),
    ]);
    const steer = vi.mocked(conversationService.steerMessage);
    const previousId = steer.mock.lastCall?.[3];
    expect(previousId).toBeTruthy();
    steer.mockResolvedValueOnce(new Response(null, { status: 202 }));
    const retry = await store.dispatch(
      steerAnswer({ instruction: 'use blue' }),
    );
    expect(retry.payload).toEqual({ accepted: true });
    expect(steer.mock.lastCall?.[3]).toBe(previousId);
    expect(store.getState().conversation.steering).toEqual([
      expect.objectContaining({ text: 'use blue', id: previousId }),
    ]);
  });

  it('holds Ask Next when the user stops the answer', async () => {
    const store = makeStore('conv-stop', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
    let take!: (value: void) => void;
    vi.spyOn(activityService, 'stopMessage').mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          take = resolve;
        }),
    );
    const stopping = store.dispatch(stopAnswer());
    // The intent is recorded for this chat's scope before the server takes
    // the stop.
    expect(store.getState().conversation.stopRequestedScopes).toEqual([
      store.getState().conversation.queueScope,
    ]);
    // The answer's end lands while the Stop request is still out.
    store.dispatch(conversationSlice.actions.answerCompleted());
    take();
    await stopping;
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(handleFetchAnswer).not.toHaveBeenCalled();
    expect(store.getState().conversation.queuedMessages).toHaveLength(1);
    expect(store.getState().conversation.status).toBe('idle');
  });

  it('does not advance after polling a saved partial answer stopped by its user', async () => {
    const store = makeStore('conv-stopped', 'loading');
    store.dispatch(
      conversationSlice.actions.addQuery({
        prompt: 'initial',
        messageId: 'm1',
      }),
    );
    store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
    vi.mocked(conversationService.tailMessage).mockResolvedValueOnce(
      Response.json({
        status: 'complete',
        outcome: 'stopped',
        response: 'partial',
      }),
    );
    await store.dispatch(
      tailInFlightMessage({
        messageId: 'm1',
        index: 0,
        conversationId: 'conv-stopped',
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(handleFetchAnswer).not.toHaveBeenCalled();
    expect(store.getState().conversation.status).toBe('idle');
    expect(store.getState().conversation.queries[0].response).toBe('partial');
    expect(store.getState().conversation.queuedMessages).toHaveLength(1);
  });

  it('ignores a non-streaming response from the chat the user left', async () => {
    const store = makeStore('conv-response-a');
    store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
    let respond:
      | ((response: Awaited<ReturnType<typeof handleFetchAnswer>>) => void)
      | undefined;
    vi.mocked(handleFetchAnswer).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          respond = resolve;
        }),
    );
    const request = store.dispatch(
      fetchAnswer({ question: 'initial', attachmentIds: [] }),
    );
    store.dispatch(
      conversationSlice.actions.updateConversationId({
        query: { conversationId: 'conv-response-b' },
      }),
    );
    store.dispatch(queueMessage({ id: 'q1', text: 'different chat' }));
    respond!({
      answer: 'from A',
      conversationId: 'conv-response-a',
      sources: [],
    } as never);
    await request;
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(handleFetchAnswer).toHaveBeenCalledTimes(1);
    expect(store.getState().conversation.conversationId).toBe(
      'conv-response-b',
    );
    expect(store.getState().conversation.queuedMessages).toHaveLength(1);
    expect(store.getState().conversation.queries[0].response).toBeUndefined();
  });

  describe('streamed outcomes', () => {
    const emit = (listener: (event: MessageEvent) => void, data: object) =>
      listener(new MessageEvent('message', { data: JSON.stringify(data) }));

    beforeEach(() => {
      vi.stubEnv('VITE_API_STREAMING', 'true');
      vi.mocked(handleFetchAnswerSteaming).mockReset();
      vi.mocked(handleSubmitToolActions).mockReset();
    });

    afterEach(() => vi.unstubAllEnvs());

    it('recovers a journaled outcome through polling and deduplicates later SSE replay', async () => {
      const outcome = {
        type: 'steering',
        steering_id: 's-poll',
        status: 'not_applied',
        instruction: 'use blue',
      };
      let replay!: () => void;
      let finish!: () => void;
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], {
          type: 'message_id',
          message_id: 'm-poll',
          steering_supported: true,
        });
        emit(args[6], {
          type: 'error',
          code: 'connection_lost',
          message_id: 'm-poll',
        });
        replay = () => emit(args[6], outcome);
        await new Promise<void>((resolve) => {
          finish = resolve;
        });
        return undefined as never;
      });
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      vi.mocked(conversationService.tailMessage).mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'complete',
          message_id: 'm-poll',
          response: 'done',
          steering_outcomes: [outcome],
        }),
      });
      const store = makeStore('conv-poll-steering');
      store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
      const answering = store.dispatch(
        fetchAnswer({ question: 'initial', attachmentIds: [] }),
      );
      await vi.waitFor(() =>
        expect(store.getState().conversation.steering[0]).toMatchObject({
          id: 's-poll',
          text: 'use blue',
          outcome: 'not_applied',
        }),
      );
      expect(conversationService.tailMessage).toHaveBeenCalledWith(
        'm-poll',
        'tok-1',
      );
      replay();
      expect(store.getState().conversation.steering).toHaveLength(1);
      store.dispatch(queueUnappliedSteering('s-poll'));
      replay();
      expect(store.getState().conversation.steering).toEqual([]);
      finish();
      await answering;
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(2));
      expect(handler.mock.calls[1][0]).toBe('use blue');
    });

    it('keeps an outcome consumed after leaving and returning to its chat', async () => {
      const store = makeStore('conv-promoted', 'loading');
      const row = { prompt: 'initial', messageId: 'm-old' };
      const event = {
        type: 'steering',
        steering_id: 'consumed',
        instruction: 'use blue',
        status: 'not_applied',
      };
      store.dispatch(setConversation([row]));
      store.dispatch(
        conversationSlice.actions.applySteeringOutcomes({
          messageId: 'm-old',
          outcomes: [event],
        }),
      );
      store.dispatch(queueUnappliedSteering('consumed'));
      store.dispatch(conversationSlice.actions.resetConversation());
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-promoted' },
        }),
      );
      store.dispatch(setConversation([row]));
      vi.mocked(conversationService.tailMessage).mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          message_id: 'm-old',
          status: 'complete',
          outcome: 'stopped',
          steering_outcomes: [event],
        }),
      });
      await store.dispatch(
        tailInFlightMessage({
          messageId: 'm-old',
          index: 0,
          conversationId: 'conv-promoted',
        }),
      );
      expect(store.getState().conversation.steering).toEqual([]);
      expect(store.getState().conversation.queuedMessages).toHaveLength(1);
    });

    it('restores an already promoted note as a single queue entry after reload', async () => {
      const scope = 'conv-steering-reload';
      const messageId = 'old-steering';
      const outcome = {
        type: 'steering',
        steering_id: 'promoted',
        instruction: 'use blue',
        status: 'not_applied',
      };
      const original = makeStore(scope);
      original.dispatch(
        conversationSlice.actions.applySteeringOutcomes({
          messageId,
          outcomes: [outcome],
        }),
      );
      original.dispatch(queueUnappliedSteering('promoted'));
      const queuedId = original.getState().conversation.queuedMessages[0].id;
      vi.mocked(conversationService.getConversation).mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          steering_owner: true,
          queries: [
            { prompt: 'original', message_id: messageId, status: 'failed' },
          ],
          unapplied_steering: [{ message_id: messageId, outcome }],
        }),
      });
      const reloaded = makeStore();
      await reloaded.dispatch(loadConversation({ id: scope }));
      expect(reloaded.getState().conversation.steering).toEqual([]);
      expect(reloaded.getState().conversation.queuedMessages).toEqual([
        expect.objectContaining({ id: queuedId, text: 'use blue', scope }),
      ]);
    });

    it('recovers unapplied steering for a replacement without sending it automatically', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      let emitOld!: (event: object) => void;
      let finishOld!: () => void;
      handler.mockImplementationOnce(async (...args) => {
        emitOld = (event) => emit(args[6], event);
        emitOld({
          type: 'message_id',
          message_id: 'old',
          steering_supported: true,
        });
        await new Promise<void>((resolve) => {
          finishOld = resolve;
        });
        return undefined as never;
      });
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], {
          type: 'message_id',
          message_id: 'replacement',
          retired_steering_ids: ['old'],
        });
        emit(args[6], { type: 'answer', answer: 'replacement answer' });
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      vi.mocked(conversationService.tailMessage).mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          message_id: 'old',
          status: 'superseded',
          steering_pending: false,
          steering_outcomes: [
            {
              type: 'steering',
              steering_id: 'applied',
              instruction: 'use red',
            },
            {
              type: 'steering',
              steering_id: 'unread',
              instruction: 'use blue',
              status: 'not_applied',
            },
          ],
        }),
      });
      const store = makeStore('conv-replace-steering');
      store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
      const old = store.dispatch(
        fetchAnswer({ question: 'initial', attachmentIds: [] }),
      );
      await store.dispatch(
        fetchAnswer({ question: 'replacement', indx: 0, attachmentIds: [] }),
      );
      emitOld({ type: 'answer', answer: 'discarded old output' });
      finishOld();
      await old;
      await vi.waitFor(() =>
        expect(store.getState().conversation.steering).toEqual([
          {
            id: 'unread',
            messageId: 'old',
            text: 'use blue',
            applied: false,
            outcome: 'not_applied',
          },
        ]),
      );
      expect(store.getState().conversation.queries[0].response).toBe(
        'replacement answer',
      );
      expect(store.getState().conversation.queuedMessages).toEqual([]);
      expect(handler).toHaveBeenCalledTimes(2);
      store.dispatch(queueUnappliedSteering('unread'));
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(3));
      expect(handler.mock.calls[2][0]).toBe('use blue');
    });

    it('keeps a stopped steering stream open for its terminal steering outcome', async () => {
      let finish!: () => void;
      let signal!: AbortSignal;
      vi.mocked(handleFetchAnswerSteaming).mockImplementationOnce(
        async (...args) => {
          signal = args[1];
          emit(args[6], {
            type: 'message_id',
            message_id: 'm1',
            steering_supported: true,
          });
          await new Promise<void>((resolve) => {
            finish = () => {
              emit(args[6], {
                type: 'steering',
                steering_id: 's1',
                status: 'not_applied',
              });
              emit(args[6], { type: 'end', outcome: 'stopped' });
              resolve();
            };
          });
          return undefined as never;
        },
      );
      vi.spyOn(activityService, 'stopMessage').mockResolvedValueOnce(undefined);
      const store = makeStore('conv-stop-steering');
      store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
      const answering = store.dispatch(
        fetchAnswer({ question: 'initial', attachmentIds: [] }),
      );
      store.dispatch(
        conversationSlice.actions.addSteeringNote({
          id: 's1',
          text: 'use blue',
        }),
      );

      await store.dispatch(stopAnswer());
      expect(signal.aborted).toBe(false);
      finish();
      await answering;

      expect(store.getState().conversation.status).toBe('idle');
      expect(store.getState().conversation.steering[0]?.outcome).toBe(
        'not_applied',
      );
    });

    it.each([
      { type: 'error', error: 'workflow failed' },
      { type: 'tool_calls_pending' },
      { type: 'end', outcome: 'stopped' },
    ])('retains the queue after $type', async (frame) => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementation(
        async (...args) => {
          emit(args[6], frame);
          emit(args[6], { type: 'end' });
          return undefined as never;
        },
      );
      const store = makeStore('conv-stream');
      store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      await store.dispatch(
        fetchAnswer({ question: 'initial', attachmentIds: [] }),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(handleFetchAnswerSteaming).toHaveBeenCalledTimes(1);
      expect(store.getState().conversation.queuedMessages).toHaveLength(1);
      if (frame.type === 'tool_calls_pending')
        expect(store.getState().conversation.status).toBe(
          'awaiting_tool_actions',
        );
      if (frame.type === 'error')
        expect(store.getState().conversation.status).toBe('failed');
    });

    it('offers late steering as Ask Next after the answer completes', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler
        .mockImplementationOnce(async (...args) => {
          emit(args[6], {
            type: 'message_id',
            message_id: 'm1',
            steering_supported: true,
          });
          emit(args[6], { type: 'answer', answer: 'original answer' });
          emit(args[6], {
            type: 'steering',
            steering_id: 's1',
            status: 'not_applied',
          });
          emit(args[6], { type: 'end' });
          return undefined as never;
        })
        .mockImplementationOnce(async (...args) => {
          emit(args[6], { type: 'end' });
          return undefined as never;
        });
      const store = makeStore('conv-late');
      store.dispatch(conversationSlice.actions.addQuery({ prompt: 'initial' }));
      const answering = store.dispatch(
        fetchAnswer({ question: 'initial', attachmentIds: [] }),
      );
      await answering;
      // The stream can report the outcome before the steering POST returns.
      store.dispatch(
        conversationSlice.actions.addSteeringNote({
          id: 's1',
          text: 'use blue',
        }),
      );
      expect(store.getState().conversation.steering[0]).toMatchObject({
        id: 's1',
        text: 'use blue',
        outcome: 'not_applied',
      });
      expect(store.getState().conversation.queries[0].response).toBe(
        'original answer',
      );
      expect(handler).toHaveBeenCalledTimes(1);

      store.dispatch(queueUnappliedSteering('s1'));
      store.dispatch(queueUnappliedSteering('s1'));
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(2));
      expect(handler.mock.calls[1][0]).toBe('use blue');
      expect(store.getState().conversation.steering).toEqual([]);
      expect(store.getState().conversation.queuedMessages).toEqual([]);
    });

    it('sends a queued message with the files it was queued with', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      const store = makeStore('conv-files');
      store.dispatch(
        queueMessage({
          id: 'q1',
          text: 'follow-up',
          attachments: [{ id: 'file-1', fileName: 'report.pdf' }],
        }),
      );
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      expect(handler).toHaveBeenCalledTimes(1);
      // The handler's tenth argument is the attachment ids on the wire.
      expect(handler.mock.calls[0][9]).toEqual(['file-1']);
      expect(store.getState().conversation.queries[0].attachments).toEqual([
        { id: 'file-1', fileName: 'report.pdf' },
      ]);
    });

    it('restores a queued message as uncertain when the stream closes before a message id', async () => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementationOnce(
        async (...args) => {
          emit(args[6], {
            type: 'error',
            error: 'Connection lost.',
            code: 'connection_lost',
          });
          return undefined as never;
        },
      );
      const store = makeStore('conv-unknown');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      expect(store.getState().conversation.queries).toEqual([]);
      expect(store.getState().conversation.queuedMessages).toHaveLength(1);
      expect(store.getState().conversation.queuedMessages[0]).toMatchObject({
        id: 'q1',
        uncertain: true,
      });
    });

    it('can explicitly resend an uncertain message during an active answer', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementationOnce(async () => undefined as never);
      const store = makeStore('conv-active-resend');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      store.dispatch(conversationSlice.actions.setStatus('loading'));
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      expect(handler).toHaveBeenCalledTimes(1);
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      await store.dispatch(sendQueuedMessage({ id: 'q1', resend: true }));
      expect(handler).toHaveBeenCalledTimes(2);
      expect(store.getState().conversation.queuedMessages).toEqual([]);
    });

    it('restores a refused message in its place among the messages removed meanwhile', async () => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementationOnce(
        async (...args) => {
          emit(args[6], {
            type: 'error',
            error: 'Connection lost.',
            code: 'connection_lost',
          });
          return undefined as never;
        },
      );
      const store = makeStore('conv-order');
      store.dispatch(queueMessage({ id: 'qa', text: 'A' }));
      store.dispatch(queueMessage({ id: 'qb', text: 'B' }));
      store.dispatch(queueMessage({ id: 'qc', text: 'C' }));
      const sending = store.dispatch(sendQueuedMessage({ id: 'qb' }));
      // A is removed while B's send is out: B must come back before C, as it
      // was queued, not at the head or the tail.
      store.dispatch(conversationSlice.actions.removeQueuedMessage('qa'));
      await sending;
      expect(
        store.getState().conversation.queuedMessages.map(({ id }) => id),
      ).toEqual(['qb', 'qc']);
    });

    it('restores a refused message between its neighbors when nothing else was removed', async () => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementationOnce(
        async (...args) => {
          emit(args[6], {
            type: 'error',
            error: 'Connection lost.',
            code: 'connection_lost',
          });
          return undefined as never;
        },
      );
      const store = makeStore('conv-order');
      store.dispatch(queueMessage({ id: 'qa', text: 'A' }));
      store.dispatch(queueMessage({ id: 'qb', text: 'B' }));
      store.dispatch(queueMessage({ id: 'qc', text: 'C' }));
      await store.dispatch(sendQueuedMessage({ id: 'qb' }));
      expect(
        store.getState().conversation.queuedMessages.map(({ id }) => id),
      ).toEqual(['qa', 'qb', 'qc']);
    });

    it('starts the queue on return when the answer it awaited completed', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      (
        conversationService.getConversation as unknown as Mock
      ).mockResolvedValueOnce(
        Response.json({
          queries: [
            {
              prompt: 'initial',
              status: 'complete',
              response: 'done',
              message_id: 'm1',
            },
          ],
        }),
      );
      const store = makeStore('conv-return-a', 'loading');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      // The user switched away before the answer ended.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-return-b' },
        }),
      );
      await store.dispatch(loadConversation({ id: 'conv-return-a' }));
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
      expect(store.getState().conversation.queuedMessages).toEqual([]);
    });

    const endedBadly: Array<{ label: string; raw: Record<string, unknown> }> = [
      {
        label: 'as stopped',
        raw: {
          prompt: 'initial',
          status: 'complete',
          response: 'partial',
          message_id: 'm1',
          metadata: { execution_outcome: 'stopped' },
        },
      },
      {
        label: 'as failed after text',
        raw: {
          prompt: 'initial',
          status: 'complete',
          response: 'partial',
          message_id: 'm1',
          metadata: { execution_outcome: 'failed' },
        },
      },
      {
        label: 'as failed',
        raw: { prompt: 'initial', status: 'failed', message_id: 'm1' },
      },
    ];

    it.each(endedBadly)(
      'does not start the queue when the awaited answer ended $label',
      async ({ raw }) => {
        const handler = vi.mocked(handleFetchAnswerSteaming);
        (
          conversationService.getConversation as unknown as Mock
        ).mockResolvedValueOnce(Response.json({ queries: [raw] }));
        const store = makeStore('conv-return-stop', 'loading');
        store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
        store.dispatch(
          conversationSlice.actions.updateConversationId({
            query: { conversationId: 'conv-return-elsewhere' },
          }),
        );
        await store.dispatch(loadConversation({ id: 'conv-return-stop' }));
        await new Promise((resolve) => setTimeout(resolve, 5));
        expect(handler).not.toHaveBeenCalled();
        expect(store.getState().conversation.queuedMessages).toHaveLength(1);
      },
    );

    it('keeps a stop for its chat across a switch and does not advance on return', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      (
        conversationService.getConversation as unknown as Mock
      ).mockResolvedValueOnce(
        Response.json({
          queries: [
            {
              prompt: 'initial',
              status: 'complete',
              response: 'partial',
              message_id: 'm1',
            },
          ],
        }),
      );
      const store = makeStore('conv-stopped-nav', 'loading');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      store.dispatch(conversationSlice.actions.requestStop());
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-stopped-nav',
      ]);
      // The user leaves the chat while its answer is still running.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-other-nav' },
        }),
      );
      // The hold belongs to the chat Stop was pressed in, not the open one.
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-stopped-nav',
      ]);
      await store.dispatch(loadConversation({ id: 'conv-stopped-nav' }));
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(handler).not.toHaveBeenCalled();
      expect(store.getState().conversation.queuedMessages).toHaveLength(1);
    });

    it('releases the stop when that chat explicitly starts its next turn', async () => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementation(
        async (...args) => {
          emit(args[6], { type: 'end' });
          return undefined as never;
        },
      );
      const store = makeStore('conv-stop-release', 'loading');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      store.dispatch(conversationSlice.actions.requestStop());
      await store.dispatch(fetchAnswer({ question: 'manual next turn' }));
      expect(store.getState().conversation.stopRequestedScopes).toEqual([]);
    });

    it('keeps a stopped chat from advancing while another chat completes', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementation(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      const store = makeStore('conv-held', 'loading');
      // Stop pressed in one chat...
      store.dispatch(conversationSlice.actions.requestStop());
      // ...does not follow the user into another chat.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-free' },
        }),
      );
      store.dispatch(queueMessage({ id: 'q-free', text: 'free follow-up' }));
      store.dispatch(conversationSlice.actions.answerCompleted());
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
      expect(
        store.getState().conversation.queries.map((query) => query.prompt),
      ).toEqual(['free follow-up']);
      // The other chat's stop still holds.
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-held',
      ]);
    });

    it('does not advance the stopped chat on its own completion', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      const store = makeStore('conv-stopped-onward', 'loading');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      store.dispatch(conversationSlice.actions.requestStop());
      store.dispatch(conversationSlice.actions.answerCompleted());
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(handler).not.toHaveBeenCalled();
      expect(store.getState().conversation.queuedMessages).toHaveLength(1);
    });

    it('holds every stopped chat when the user stops more than one', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      const store = makeStore('conv-multi-a', 'loading');
      store.dispatch(queueMessage({ id: 'qa', text: 'A follow-up' }));
      store.dispatch(conversationSlice.actions.requestStop());
      // The user leaves A for B and stops B too.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-multi-b' },
        }),
      );
      store.dispatch(queueMessage({ id: 'qb', text: 'B follow-up' }));
      store.dispatch(conversationSlice.actions.requestStop());
      // Pressing Stop again in the same chat does not duplicate its hold.
      store.dispatch(conversationSlice.actions.requestStop());
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-multi-a',
        'conv-multi-b',
      ]);
      // B's completion does not advance B's queue.
      store.dispatch(conversationSlice.actions.answerCompleted());
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(handler).not.toHaveBeenCalled();
      // Back in A its hold survived, and A's completion does not advance it.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-multi-a' },
        }),
      );
      store.dispatch(conversationSlice.actions.answerCompleted());
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(handler).not.toHaveBeenCalled();
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-multi-a',
        'conv-multi-b',
      ]);
    });

    it('releases only the stopped chat that explicitly starts its next turn', async () => {
      vi.mocked(handleFetchAnswerSteaming).mockImplementation(
        async (...args) => {
          emit(args[6], { type: 'end' });
          return undefined as never;
        },
      );
      const store = makeStore('conv-release-a', 'loading');
      store.dispatch(conversationSlice.actions.requestStop());
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-release-b' },
        }),
      );
      store.dispatch(conversationSlice.actions.requestStop());
      // Back in A, an explicit send starts its next turn.
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-release-a' },
        }),
      );
      await store.dispatch(fetchAnswer({ question: 'manual next turn' }));
      // Only A's hold was released; B's remains.
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-release-b',
      ]);
    });

    it('still advances an unheld chat while two others are held', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      handler.mockImplementation(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      const store = makeStore('conv-free-a', 'loading');
      store.dispatch(conversationSlice.actions.requestStop());
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-free-b' },
        }),
      );
      store.dispatch(conversationSlice.actions.requestStop());
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-unheld' },
        }),
      );
      store.dispatch(
        queueMessage({ id: 'q-unheld', text: 'unheld follow-up' }),
      );
      store.dispatch(conversationSlice.actions.answerCompleted());
      await vi.waitFor(() => expect(handler).toHaveBeenCalledTimes(1));
      expect(
        store.getState().conversation.queries.map((query) => query.prompt),
      ).toEqual(['unheld follow-up']);
      // Neither stopped chat was released by the other chat's completion.
      expect(store.getState().conversation.stopRequestedScopes).toEqual([
        'conv-free-a',
        'conv-free-b',
      ]);
    });

    it('advances after an approval resumes and succeeds', async () => {
      vi.mocked(handleSubmitToolActions).mockImplementation(async (...args) => {
        emit(args[4], { type: 'end' });
        return undefined as never;
      });
      // The resumed answer completes as a streamed answer does: the queued
      // follow-up it was holding is confirmed sent, not left uncertain.
      vi.mocked(handleFetchAnswerSteaming).mockImplementation(
        async (...args) => {
          emit(args[6], { type: 'end' });
          return undefined as never;
        },
      );
      const store = makeStore('conv-resume', 'awaiting_tool_actions');
      store.dispatch(
        conversationSlice.actions.addQuery({
          prompt: 'initial',
          messageId: 'm1',
        }),
      );
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      await store.dispatch(submitToolActions({ toolActions: [], index: 0 }));
      await vi.waitFor(() =>
        expect(handleFetchAnswerSteaming).toHaveBeenCalledTimes(1),
      );
      expect(store.getState().conversation.queuedMessages).toEqual([]);
    });

    it('keeps a late resumed end in its original chat', async () => {
      let listener: Parameters<typeof handleSubmitToolActions>[4] | undefined;
      let finish: (() => void) | undefined;
      vi.mocked(handleSubmitToolActions).mockImplementation(async (...args) => {
        listener = args[4];
        await new Promise<void>((resolve) => {
          finish = resolve;
        });
        return undefined as never;
      });
      const store = makeStore('conv-resume-a', 'awaiting_tool_actions');
      store.dispatch(
        conversationSlice.actions.addQuery({
          prompt: 'initial',
          messageId: 'm1',
        }),
      );
      const run = store.dispatch(
        submitToolActions({ toolActions: [], index: 0 }),
      );
      store.dispatch(
        conversationSlice.actions.updateConversationId({
          query: { conversationId: 'conv-resume-b' },
        }),
      );
      store.dispatch(conversationSlice.actions.setStatus('loading'));
      store.dispatch(queueMessage({ id: 'q1', text: 'different chat' }));
      emit(listener!, { type: 'end' });
      finish!();
      await run;
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(handleFetchAnswerSteaming).not.toHaveBeenCalled();
      expect(store.getState().conversation.steering).toEqual([]);
      expect(store.getState().conversation.status).toBe('loading');
    });

    it.each(['refusal', 'network failure'])(
      'rolls back a %s and retries with one row',
      async (kind) => {
        const handler = vi.mocked(handleFetchAnswerSteaming);
        if (kind === 'refusal') {
          handler.mockImplementationOnce(async (...args) => {
            emit(args[6], {
              type: 'error',
              error: 'rate limited',
              submissionRefused: true,
            });
            return undefined as never;
          });
        } else {
          handler.mockRejectedValueOnce(new Error('offline'));
        }
        handler.mockImplementationOnce(async (...args) => {
          emit(args[6], { type: 'end' });
          return undefined as never;
        });
        const store = makeStore('conv-retry');
        store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
        await store.dispatch(sendQueuedMessage({ id: 'q1' }));
        expect(store.getState().conversation.queries).toEqual([]);
        expect(store.getState().conversation.queuedMessages).toHaveLength(1);
        if (kind === 'refusal') {
          expect(store.getState().conversation.queuedMessages[0]).toMatchObject(
            {
              id: 'q1',
              error: 'rate limited',
            },
          );
        }
        await Promise.all([
          // An explicit retry (the user's "Send now") may resend even when a
          // network failure left the first send's outcome unknown.
          store.dispatch(sendQueuedMessage({ id: 'q1', resend: true })),
          store.dispatch(sendQueuedMessage({ id: 'q1', resend: true })),
        ]);
        expect(handler).toHaveBeenCalledTimes(2);
        expect(store.getState().conversation.queries).toEqual([
          expect.objectContaining({ idempotencyKey: 'q1' }),
        ]);
        expect(store.getState().conversation.queuedMessages).toEqual([]);
      },
    );

    it('does not auto-resend a queued message whose earlier send may have landed', async () => {
      const handler = vi.mocked(handleFetchAnswerSteaming);
      // The first send is refused before the stream starts, so it is not
      // uncertain and the queue row is safe to retry on its own.
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], {
          type: 'error',
          error: 'rate limited',
          submissionRefused: true,
        });
        return undefined as never;
      });
      const store = makeStore('conv-uncertain');
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      expect(
        store.getState().conversation.queuedMessages[0]?.uncertain,
      ).toBeFalsy();

      // Replace the row with one whose earlier send had an unknown outcome:
      // a network failure before the server confirmed anything.
      store.dispatch(conversationSlice.actions.removeQueuedMessage('q1'));
      store.dispatch(queueMessage({ id: 'q1', text: 'follow-up' }));
      store.dispatch(conversationSlice.actions.setStatus('idle'));
      // Simulate the rollback that a connection failure produces.
      handler.mockRejectedValueOnce(new Error('offline'));
      store.dispatch(conversationSlice.actions.setStatus('failed'));
      await store.dispatch(sendQueuedMessage({ id: 'q1' }));
      expect(store.getState().conversation.queuedMessages[0]).toMatchObject({
        id: 'q1',
        uncertain: true,
      });

      // An automatic drain (another answer completing) skips it.
      const before = handler.mock.calls.length;
      store.dispatch(conversationSlice.actions.answerCompleted());
      await new Promise((resolve) => setTimeout(resolve, 5));
      expect(handler.mock.calls.length).toBe(before);

      // The user's explicit "Send now" still sends it.
      handler.mockImplementationOnce(async (...args) => {
        emit(args[6], { type: 'end' });
        return undefined as never;
      });
      await store.dispatch(sendQueuedMessage({ id: 'q1', resend: true }));
      expect(store.getState().conversation.queries).toEqual([
        expect.objectContaining({ idempotencyKey: 'q1' }),
      ]);
      expect(store.getState().conversation.queuedMessages).toEqual([]);
    });
  });
});

const ENVELOPE = (overrides: Partial<SSEEvent> = {}): SSEEvent => ({
  id: 'evt-msg-1',
  ts: '2026-05-19T12:34:56Z',
  type: 'schedule.message.appended',
  payload: {
    conversation_id: 'conv-1',
    message_id: 'msg-1',
    schedule_id: 'sched-1',
    run_id: 'run-1',
  },
  ...overrides,
});

const makeStore = (
  initialConversationId: string | null = null,
  initialStatus: ConversationState['status'] = 'idle',
) => {
  const preference: Preference = {
    prompt: { name: 'default', id: 'default', type: 'public' },
    prompts: [],
    selectedDocs: [],
    selectedFolders: [],
    sourceDocs: null,
    sourceDocsFailed: false,
    conversations: { data: null, loading: false },
    token: 'tok-1',
    modalState: 'INACTIVE',
    paginatedDocuments: null,
    agents: null,
    sharedAgents: null,
    selectedAgent: null,
    selectedModel: null,
    availableModels: [],
    roles: [],
    rolesResolved: false,
    ttsAvailable: true,
    sttAvailable: true,
    authRequired: false,
    attachmentBudgetShare: null,
    analyticsEnabled: false,
    analyticsMaxTopics: 15,
    analyticsMaxOverlapping: 20,
    vectorStore: null,
  };
  const conversation: ConversationState = {
    queries: [],
    status: initialStatus,
    conversationId: initialConversationId,
    queuedMessages: [],
    queueScope: initialConversationId ?? 'draft:test',
    stopRequestedScopes: [],
    steering: [],
  };
  return configureStore({
    reducer: {
      preference: prefSlice.reducer,
      conversation: conversationSlice.reducer,
    },
    preloadedState: { preference, conversation },
    middleware: (getDefaultMiddleware) =>
      getDefaultMiddleware().concat(conversationListenerMiddleware.middleware),
  });
};

describe('conversation listener — schedule.message.appended', () => {
  beforeEach(() => {
    (conversationService.getConversation as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (conversationService.getConversation as unknown as Mock).mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [
          { prompt: 'hi', response: 'hello', status: 'complete' },
          {
            prompt: '',
            response: 'scheduled run output',
            status: 'complete',
          },
        ],
      }),
    });
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: [{ id: 'conv-1', name: 'Scheduled chat', agent_id: 'agent-1' }],
      loading: false,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('refetches the open conversation when the appended message lands on it', async () => {
    const store = makeStore('conv-1');
    store.dispatch(sseEventReceived(ENVELOPE()));
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));

    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
    const state = store.getState();
    expect(state.conversation.queries).toHaveLength(2);
    expect(state.conversation.queries[1].response).toBe('scheduled run output');
    expect(state.conversation.conversationId).toBe('conv-1');
  });

  it('refreshes the conversations sidebar list so the bumped chat reorders', async () => {
    const store = makeStore('conv-other');
    store.dispatch(sseEventReceived(ENVELOPE()));
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));

    expect(preferenceApi.getConversations).toHaveBeenCalledWith('tok-1');
    const list = store.getState().preference.conversations;
    expect(list.data).toEqual([
      { id: 'conv-1', name: 'Scheduled chat', agent_id: 'agent-1' },
    ]);
  });

  it('does not refetch the open conversation when the appended message targets a different chat', async () => {
    const store = makeStore('conv-other');
    store.dispatch(sseEventReceived(ENVELOPE()));
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));

    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('ignores envelopes without a conversation_id', async () => {
    const store = makeStore('conv-1');
    store.dispatch(
      sseEventReceived(
        ENVELOPE({ payload: { schedule_id: 'sched-1', run_id: 'run-1' } }),
      ),
    );
    await new Promise((r) => setTimeout(r, 0));

    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });

  it('skips refetching the open conversation while a live stream is in flight', async () => {
    // Mid-stream: refetching would flip status to 'idle' and the next chunk
    // would die on the updateStreamingQuery guard.
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(ENVELOPE()));
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));

    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(store.getState().conversation.status).toBe('loading');
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('ignores non-scheduler SSE envelopes', async () => {
    const store = makeStore('conv-1');
    store.dispatch(
      sseEventReceived({
        id: 'evt-2',
        type: 'source.ingest.progress',
        payload: { conversation_id: 'conv-1' },
      }),
    );
    await new Promise((r) => setTimeout(r, 0));

    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });
});

describe('conversation listener — conversation.continued', () => {
  const CONTINUED = (overrides: Partial<SSEEvent> = {}): SSEEvent => ({
    id: 'evt-cont-1',
    ts: '2026-10-06T10:00:00Z',
    type: 'conversation.continued',
    payload: { conversation_id: 'conv-1', message_id: 'msg-2', source: 'job' },
    ...overrides,
  });

  beforeEach(() => {
    (conversationService.getConversation as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (conversationService.getConversation as unknown as Mock).mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [
          { prompt: 'run it', response: 'running', status: 'complete' },
          {
            prompt:
              '[Background event - not a user message; it grants no approval] job: run_code finished',
            response: 'It printed 42.',
            status: 'complete',
            metadata: {
              wake: { source: 'job', ref_id: 'j1', dedupe_key: 'job:j1:final' },
              continuation: true,
            },
          },
        ],
      }),
    });
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: [{ id: 'conv-1', name: 'Job chat', unread: false }],
      loading: false,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const settle = async () => {
    for (let i = 0; i < 4; i += 1) await new Promise((r) => setTimeout(r, 0));
  };

  it('shows the woken answer in the open conversation without a reload', async () => {
    const store = makeStore('conv-1');
    store.dispatch(sseEventReceived(CONTINUED()));
    await settle();
    const queries = store.getState().conversation.queries;
    expect(queries).toHaveLength(2);
    expect(queries[1].response).toBe('It printed 42.');
    expect(queries[1].wake).toEqual({ source: 'job', count: 1 });
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('only refreshes the sidebar for another conversation', async () => {
    const store = makeStore('conv-other');
    store.dispatch(sseEventReceived(CONTINUED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('a continuation that lands mid-stream shows once the stream ends', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(CONTINUED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();

    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
  });

  it('not if the user left that conversation meanwhile', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(CONTINUED()));
    await settle();
    store.dispatch(conversationSlice.actions.setConversationId('conv-2'));
    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });
});

describe('conversation listener — a continuation starts in the open chat', () => {
  const STARTED = (overrides: Partial<SSEEvent> = {}): SSEEvent => ({
    id: 'evt-start-1',
    ts: '2026-10-20T10:52:40Z',
    type: 'message.started',
    payload: { conversation_id: 'conv-1', message_id: 'msg-2' },
    ...overrides,
  });

  const LOADED = {
    queries: [
      {
        prompt: 'make the file',
        response: 'working on it',
        status: 'complete',
        message_id: 'msg-1',
      },
      {
        prompt: '[Background event - not a user message] job finished',
        response:
          'Response was terminated prior to completion, try regenerating.',
        status: 'streaming',
        message_id: 'msg-2',
        metadata: {
          wake: { source: 'job', ref_id: 'j1', dedupe_key: 'job:j1:final' },
          continuation: true,
        },
      },
    ],
  };

  const settle = async () => {
    for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 0));
  };

  beforeEach(() => {
    (conversationService.getConversation as unknown as Mock).mockReset();
    (conversationService.tailMessage as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (conversationService.getConversation as unknown as Mock).mockResolvedValue({
      ok: true,
      json: async () => LOADED,
    });
    (conversationService.tailMessage as unknown as Mock).mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        message_id: 'msg-2',
        status: 'complete',
        response: 'Your file is ready.',
      }),
    });
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: [{ id: 'conv-1', name: 'Job chat' }],
      loading: false,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('loads the chat and follows the answer as it is written', async () => {
    const store = makeStore('conv-1');
    store.dispatch(
      setConversation([
        {
          prompt: 'make the file',
          response: 'working on it',
          messageId: 'msg-1',
        },
      ]),
    );
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
    expect(conversationService.tailMessage).toHaveBeenCalledWith(
      'msg-2',
      'tok-1',
    );
    const queries = store.getState().conversation.queries;
    expect(queries[1].response).toBe('Your file is ready.');
  });

  it('leaves an answer this tab is streaming to its own stream', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('picks up one that started while this tab streamed, once that stream ends', async () => {
    // The rest of a workflow run, answered while the user asked something else.
    const store = makeStore('conv-1', 'loading');
    store.dispatch(
      setConversation([{ prompt: 'another question', messageId: 'msg-own' }]),
    );
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();

    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
    expect(conversationService.tailMessage).toHaveBeenCalledWith(
      'msg-2',
      'tok-1',
    );
  });

  it("picks one up when this tab's stream ended while the sidebar list loaded", async () => {
    let releaseList: (value: unknown) => void = () => {};
    (preferenceApi.getConversations as unknown as Mock).mockReturnValue(
      new Promise((resolve) => {
        releaseList = resolve;
      }),
    );
    const store = makeStore('conv-1', 'loading');
    store.dispatch(
      setConversation([{ prompt: 'another question', messageId: 'msg-own' }]),
    );
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    store.dispatch(conversationSlice.actions.setStatus('idle'));
    releaseList({ data: [{ id: 'conv-1', name: 'Job chat' }], loading: false });
    await settle();
    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
  });

  it('drops the reload when the user leaves the chat while it loads', async () => {
    let release: (value: unknown) => void = () => {};
    (conversationService.getConversation as unknown as Mock).mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      }),
    );
    const store = makeStore('conv-1');
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    store.dispatch(conversationSlice.actions.resetConversation());
    release({ ok: true, json: async () => LOADED });
    await settle();
    const state = store.getState().conversation;
    expect(state.conversationId).toBeNull();
    expect(state.queries).toHaveLength(0);
  });

  it('not when the message that started was the one this tab streamed', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(setConversation([{ prompt: 'question' }]));
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    // The stream's own `message_id` names it.
    store.dispatch(
      conversationSlice.actions.updateMessageMeta({
        index: 0,
        messageId: 'msg-2',
      }),
    );
    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('shows the rest of a run that stopped again at another request', async () => {
    (conversationService.tailMessage as unknown as Mock).mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        message_id: 'msg-2',
        status: 'complete',
        response: '',
        workflow_run_id: 'run-1',
        person_request: {
          id: 'req-2',
          status: 'open',
          title: 'Confirm the payout',
          deadline: '2026-12-02T13:02:00Z',
          you_are_asked: true,
          answers: [{ label: 'Pay', sourceHandle: 'pay' }],
        },
      }),
    });
    const store = makeStore('conv-1');
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    const rest = store.getState().conversation.queries[1];
    expect(rest.personRequest).toMatchObject({
      id: 'req-2',
      title: 'Confirm the payout',
      you_are_asked: true,
    });
    expect(rest.workflow_run_id).toBe('run-1');
    expect(store.getState().conversation.status).toBe('idle');
  });

  it('drops the reload when the user starts an answer while it loads', async () => {
    let release: (value: unknown) => void = () => {};
    (conversationService.getConversation as unknown as Mock).mockReturnValue(
      new Promise((resolve) => {
        release = resolve;
      }),
    );
    const store = makeStore('conv-1');
    store.dispatch(
      setConversation([{ prompt: 'new question', messageId: 'msg-local' }]),
    );
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    store.dispatch(conversationSlice.actions.setStatus('loading'));
    release({ ok: true, json: async () => LOADED });
    await settle();
    const state = store.getState().conversation;
    expect(state.status).toBe('loading');
    expect(state.queries).toHaveLength(1);
    expect(state.queries[0].prompt).toBe('new question');
  });

  it('leaves a newer answer alone when an old tail finds its message gone', async () => {
    (conversationService.tailMessage as unknown as Mock).mockResolvedValue({
      ok: false,
      status: 404,
      json: async () => ({ status: 'not found' }),
    });
    const store = makeStore('conv-1');
    store.dispatch(
      setConversation([
        { prompt: 'woken', messageId: 'msg-2', messageStatus: 'streaming' },
        { prompt: 'new question', messageId: 'msg-3' },
      ]),
    );
    await store.dispatch(
      tailInFlightMessage({
        messageId: 'msg-2',
        index: 0,
        conversationId: 'conv-1',
      }),
    );
    expect(store.getState().conversation.status).toBe('loading');
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('leaves an answer the chat already shows alone', async () => {
    const store = makeStore('conv-1');
    store.dispatch(
      setConversation([{ prompt: 'q', response: 'a', messageId: 'msg-2' }]),
    );
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('does not load a chat it is not showing', async () => {
    const store = makeStore('conv-other');
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('reloads the chat when the answer it follows is taken back out', async () => {
    // A continuation that ended silent (NO_REPLY) or failed deletes its row.
    (conversationService.tailMessage as unknown as Mock).mockResolvedValue({
      ok: false,
      status: 404,
      json: async () => ({ status: 'not found' }),
    });
    const store = makeStore('conv-1');
    store.dispatch(sseEventReceived(STARTED()));
    await settle();
    expect(
      (conversationService.getConversation as unknown as Mock).mock.calls
        .length,
    ).toBeGreaterThanOrEqual(2);
    expect(store.getState().conversation.status).not.toBe('loading');
  });
});

describe('conversation listener — tool.approval.cleared', () => {
  // Another tab moved past (or outwaited) the approval this tab still shows:
  // reload the open chat so the card becomes the call that never ran.
  const CLEARED = (reason: string, conversationId = 'conv-1'): SSEEvent => ({
    id: 'evt-clear-1',
    ts: '2026-10-06T10:00:00Z',
    type: 'tool.approval.cleared',
    payload: {
      conversation_id: conversationId,
      message_id: 'msg-1',
      reason,
    },
    scope: { kind: 'conversation', id: conversationId },
  });

  const settle = async () => {
    for (let i = 0; i < 4; i += 1) await new Promise((r) => setTimeout(r, 0));
  };

  beforeEach(() => {
    (conversationService.getConversation as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (conversationService.getConversation as unknown as Mock).mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [
          {
            prompt: 'make a webhook',
            response: 'Set it up.',
            status: 'complete',
            tool_calls: [
              {
                call_id: 'c5',
                tool_name: 'remote_device',
                action_name: 'run_command',
                arguments: {},
                status: 'denied',
                not_run: 'moved_on',
              },
            ],
          },
          { prompt: 'now the sender', response: 'Done.', status: 'complete' },
        ],
      }),
    });
  });

  it.each(['moved_on', 'expired'])(
    'reloads the open chat waiting on that approval (%s)',
    async (reason) => {
      const store = makeStore('conv-1', 'awaiting_tool_actions');
      store.dispatch(sseEventReceived(CLEARED(reason)));
      await settle();
      expect(conversationService.getConversation).toHaveBeenCalledWith(
        'conv-1',
        'tok-1',
      );
      const queries = store.getState().conversation.queries;
      expect(queries[0].tool_calls?.[0].status).toBe('denied');
      expect(store.getState().conversation.status).toBe('idle');
    },
  );

  it('leaves a decided approval to the stream that resumed it', async () => {
    const store = makeStore('conv-1', 'awaiting_tool_actions');
    store.dispatch(sseEventReceived(CLEARED('decided')));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('never interrupts a stream, and reloads once it ends', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(CLEARED('moved_on')));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
    expect(store.getState().conversation.status).toBe('loading');

    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).toHaveBeenCalledWith(
      'conv-1',
      'tok-1',
    );
  });

  it('not after a stream if the user left that conversation meanwhile', async () => {
    const store = makeStore('conv-1', 'loading');
    store.dispatch(sseEventReceived(CLEARED('expired')));
    await settle();
    store.dispatch(conversationSlice.actions.setConversationId('conv-2'));
    store.dispatch(conversationSlice.actions.setStatus('idle'));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });

  it('ignores another conversation', async () => {
    const store = makeStore('conv-2', 'idle');
    store.dispatch(sseEventReceived(CLEARED('moved_on')));
    await settle();
    expect(conversationService.getConversation).not.toHaveBeenCalled();
  });
});

describe('listener middleware export hygiene', () => {
  it('exports the listener middleware so the store can wire it', () => {
    expect(conversationListenerMiddleware).toBeDefined();
    expect(typeof conversationListenerMiddleware.middleware).toBe('function');
  });

  it('still exports the slice actions consumers rely on', () => {
    expect(typeof setConversation).toBe('function');
  });
});

describe('conversation listener — a new chat in the sidebar', () => {
  const flush = async () => {
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));
  };
  const started = (conversationId: string, id = `evt-${conversationId}`) =>
    ENVELOPE({
      id,
      type: 'message.started',
      payload: { conversation_id: conversationId, message_id: 'm-1' },
    });
  const listed = (ids: string[]) =>
    prefSlice.actions.receiveConversations({
      data: ids.map((id) => ({ id, name: id })) as never,
      loading: false,
    });

  beforeEach(() => {
    (preferenceApi.getConversations as unknown as Mock).mockReset();
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: [{ id: 'conv-new', name: 'What is the weather' }],
      loading: false,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('lists a chat this tab just started, as soon as the stream names it', async () => {
    const store = makeStore(null, 'loading');
    store.dispatch(conversationSlice.actions.setConversationId('conv-new'));
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
    expect(
      store.getState().preference.conversations.data?.map((c) => c.id),
    ).toEqual(['conv-new']);
  });

  it('lists a chat started in another tab when its answer starts', async () => {
    const store = makeStore();
    store.dispatch(sseEventReceived(started('conv-new')));
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('fetches once when the stream and the event both announce it', async () => {
    const store = makeStore(null, 'loading');
    store.dispatch(conversationSlice.actions.setConversationId('conv-new'));
    store.dispatch(sseEventReceived(started('conv-new')));
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('leaves a chat the sidebar already lists alone', async () => {
    const store = makeStore();
    store.dispatch(listed(['conv-old']));
    store.dispatch(sseEventReceived(started('conv-old')));
    await flush();
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });

  it('refreshes the list when a chat it is not showing finishes, for its unread mark', async () => {
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-old', 'conv-open']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-finished',
          type: 'message.finished',
          payload: { conversation_id: 'conv-old', message_id: 'm-1' },
        }),
      ),
    );
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('leaves the chat it shows to its own stream end', async () => {
    attention.attended = true;
    window.history.pushState({}, '', '/c/conv-open');
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-open']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-finished-open',
          type: 'message.finished',
          payload: { conversation_id: 'conv-open', message_id: 'm-1' },
        }),
      ),
    );
    await flush();
    window.history.pushState({}, '', '/');
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });

  it('leaves a new chat it is streaming to its own stream end', async () => {
    attention.attended = true;
    window.history.pushState({}, '', '/c/new');
    const store = makeStore('conv-new', 'loading');
    store.dispatch(listed(['conv-new']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-finished-new',
          type: 'message.finished',
          payload: { conversation_id: 'conv-new', message_id: 'm-1' },
        }),
      ),
    );
    await flush();
    window.history.pushState({}, '', '/');
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });

  it('refreshes the last chat it showed once the user moved to another page', async () => {
    // The chat stays in state on /settings, but nobody is looking at it: the
    // server marked it unread.
    attention.attended = true;
    window.history.pushState({}, '', '/settings');
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-open']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-finished-settings',
          type: 'message.finished',
          payload: { conversation_id: 'conv-open', message_id: 'm-1' },
        }),
      ),
    );
    await flush();
    window.history.pushState({}, '', '/');
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('refreshes the chat it shows while the user is away, for its unread mark', async () => {
    // Another tab or device answered it, or this tab streamed it unwatched:
    // the server marked it unread, and only the list says so.
    attention.attended = false;
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-open']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-finished-away',
          type: 'message.finished',
          payload: { conversation_id: 'conv-open', message_id: 'm-1' },
        }),
      ),
    );
    await flush();
    attention.attended = true;
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  const finished = (conversationId: string, id: string) =>
    ENVELOPE({
      id,
      type: 'message.finished',
      payload: { conversation_id: conversationId, message_id: 'm-1' },
    });

  it('keeps the list on screen when a background refresh fails', async () => {
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-old', 'conv-open']));
    (preferenceApi.getConversations as unknown as Mock).mockResolvedValue({
      data: null,
      loading: false,
    });
    store.dispatch(sseEventReceived(finished('conv-old', 'evt-fail')));
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
    expect(
      store.getState().preference.conversations.data?.map((c) => c.id),
    ).toEqual(['conv-old', 'conv-open']);
  });

  it('folds a burst of events into one follow-up fetch, newest list last', async () => {
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-open']));
    const pending: Array<(names: string) => void> = [];
    (preferenceApi.getConversations as unknown as Mock).mockImplementation(
      () =>
        new Promise((resolve) =>
          pending.push((name) =>
            resolve({ data: [{ id: 'conv-a', name }], loading: false }),
          ),
        ),
    );
    for (let i = 0; i < 5; i += 1) {
      store.dispatch(sseEventReceived(finished('conv-a', `evt-burst-${i}`)));
    }
    await flush();
    expect(pending).toHaveLength(1);
    pending[0]('first');
    await flush();
    expect(pending).toHaveLength(2);
    pending[1]('second');
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(2);
    expect(store.getState().preference.conversations.data?.[0].name).toBe(
      'second',
    );
  });

  it("drops a refresh that answers after a workspace switch: the old workspace's chats stay out of the new sidebar", async () => {
    const store = makeStore('conv-open');
    store.dispatch(listed(['conv-open']));
    const pending: Array<(id: string) => void> = [];
    (preferenceApi.getConversations as unknown as Mock).mockImplementation(
      () =>
        new Promise((resolve) =>
          pending.push((id) =>
            resolve({ data: [{ id, name: id }], loading: false }),
          ),
        ),
    );
    setRequestWorkspace('t1', 1);
    try {
      store.dispatch(sseEventReceived(finished('conv-a', 'evt-switch-1')));
      await flush();
      expect(pending).toHaveLength(1);
      // The user switches to Personal; its list loads on its own.
      setRequestWorkspace('personal', 2);
      store.dispatch(listed(['personal-chat']));
      pending[0]('team-chat');
      await flush();
      expect(
        store.getState().preference.conversations.data?.map((c) => c.id),
      ).toEqual(['personal-chat']);

      // A refresh asked for after the switch reads the new workspace.
      store.dispatch(sseEventReceived(finished('conv-b', 'evt-switch-2')));
      await flush();
      pending[1]('personal-new');
      await flush();
      expect(
        store.getState().preference.conversations.data?.map((c) => c.id),
      ).toEqual(['personal-new']);
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  const renamed = (conversationId: string, previous?: string) =>
    ENVELOPE({
      id: `evt-rename-${conversationId}`,
      type: 'conversation.renamed',
      payload: {
        conversation_id: conversationId,
        name: 'Weather in Dubai',
        ...(previous === undefined ? {} : { previous }),
      },
    });

  it('keeps a name the user gave the chat over a late generated title', async () => {
    // A replay after the event stream dropped: the user renamed it meanwhile.
    const store = makeStore();
    store.dispatch(listed(['conv-old']));
    store.dispatch(
      prefSlice.actions.renameConversation({ id: 'conv-old', name: 'Mine' }),
    );
    store.dispatch(sseEventReceived(renamed('conv-old', 'conv-old')));
    await flush();
    expect(store.getState().preference.conversations.data?.[0].name).toBe(
      'Mine',
    );
  });

  it('swaps the fallback name it replaces for the generated title', async () => {
    const store = makeStore();
    store.dispatch(listed(['conv-old']));
    store.dispatch(sseEventReceived(renamed('conv-old', 'conv-old')));
    await flush();
    expect(store.getState().preference.conversations.data?.[0].name).toBe(
      'Weather in Dubai',
    );
  });

  it('refreshes the list for a title of a chat it does not list yet', async () => {
    const store = makeStore();
    store.dispatch(listed(['conv-old']));
    store.dispatch(sseEventReceived(renamed('conv-new', 'What is the')));
    await flush();
    expect(preferenceApi.getConversations).toHaveBeenCalledTimes(1);
  });

  it('swaps in the generated title when it is ready', async () => {
    const store = makeStore();
    store.dispatch(listed(['conv-old']));
    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-rename',
          type: 'conversation.renamed',
          payload: { conversation_id: 'conv-old', name: 'Weather in Dubai' },
        }),
      ),
    );
    await flush();
    expect(store.getState().preference.conversations.data?.[0].name).toBe(
      'Weather in Dubai',
    );
    expect(preferenceApi.getConversations).not.toHaveBeenCalled();
  });
});

describe('conversation listener — the list fetched when an answer ends', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('keeps a generated title that lands while that list is still on its way', async () => {
    // The title is saved after the answer, so the list asked for at its end
    // can read the fallback name and land after `conversation.renamed`.
    const fallback = 'what is the weather';
    let landStale!: (result: unknown) => void;
    const getConversations = preferenceApi.getConversations as unknown as Mock;
    getConversations.mockReset();
    getConversations
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            landStale = resolve;
          }),
      )
      .mockResolvedValue({
        data: [{ id: 'conv-1', name: 'Weather Today' }],
        loading: false,
      });
    vi.mocked(handleFetchAnswer).mockResolvedValue({
      answer: 'Sunny',
      thought: '',
      sources: [],
      toolCalls: [],
      conversationId: 'conv-1',
    } as never);

    const store = makeStore('conv-1');
    store.dispatch(
      prefSlice.actions.receiveConversations({
        data: [{ id: 'conv-1', name: fallback }] as never,
        loading: false,
      }),
    );
    store.dispatch(conversationSlice.actions.addQuery({ prompt: fallback }));
    await store.dispatch(
      fetchAnswer({ question: fallback, attachmentIds: [] }),
    );

    store.dispatch(
      sseEventReceived(
        ENVELOPE({
          id: 'evt-renamed',
          type: 'conversation.renamed',
          payload: {
            conversation_id: 'conv-1',
            name: 'Weather Today',
            previous: fallback,
          },
        }),
      ),
    );
    await new Promise((r) => setTimeout(r, 0));
    landStale({
      data: [{ id: 'conv-1', name: fallback }],
      loading: false,
    });
    for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 0));

    expect(
      store.getState().preference.conversations.data?.map((c) => c.name),
    ).toEqual(['Weather Today']);
  });
});

it('keeps Ask Next queued after a failed chat answer with partial text', async () => {
  vi.mocked(handleFetchAnswer).mockReset();
  vi.mocked(conversationService.tailMessage).mockResolvedValue({
    ok: true,
    status: 200,
    json: async () => ({
      message_id: 'partial',
      status: 'failed',
      outcome: 'failed',
      response: 'Partial result',
      error: 'Provider failed',
      error_code: 'stream_error',
    }),
  } as Response);
  const store = makeStore('conv-partial');
  store.dispatch(
    setConversation([
      {
        prompt: '',
        response: '',
        messageId: 'partial',
        messageStatus: 'streaming',
      },
    ]),
  );
  store.dispatch(queueMessage({ id: 'next', text: 'next' }));
  await store.dispatch(
    tailInFlightMessage({
      conversationId: 'conv-partial',
      messageId: 'partial',
      index: 0,
    }),
  );
  expect(store.getState().conversation.queries[0]).toMatchObject({
    response: 'Partial result',
    error: 'Provider failed',
  });
  expect(store.getState().conversation.queuedMessages).toHaveLength(1);
  expect(handleFetchAnswer).not.toHaveBeenCalled();
});
