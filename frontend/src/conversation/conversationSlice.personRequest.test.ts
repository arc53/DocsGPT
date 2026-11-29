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

// The end of a stream refreshes the sidebar list.
vi.mock('../preferences/preferenceApi', () => ({
  getConversations: vi.fn().mockResolvedValue({ data: null, loading: false }),
}));

import { configureStore } from '@reduxjs/toolkit';

import { sseEventReceived } from '../notifications/notificationsSlice';
import uploadReducer from '../upload/uploadSlice';
import { handleFetchAnswerSteaming } from './conversationHandlers';
import reducer, {
  addQuery,
  applyMessageTail,
  fetchAnswer,
  mapServerQueryToClient,
  resendQuery,
  setConversation,
  setPersonRequest,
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

const CARD = {
  id: 'req-1',
  status: 'open',
  title: 'Approve refund over €500',
  deadline: '2026-12-02T13:02:00Z',
  kind: 'step',
  message: 'Refund €640.00 to Halvorsen Logistics.',
  answers: [
    { label: 'Approve', sourceHandle: 'approve' },
    { label: 'Reject', sourceHandle: 'reject' },
  ],
  fields: [
    {
      key: 'refund_amount',
      label: 'Refund amount',
      type: 'number',
      default: '640',
    },
  ],
  created_at: '2026-11-29T13:02:00Z',
  node_id: 'ask',
  workflow_run_id: 'run-1',
  ask: { mode: 'roles', role: 'admin', configured_mode: 'roles' },
  asked: [
    { user_id: 'u-dana', label: 'dana@meridian.test' },
    { user_id: 'u-lena', label: 'lena@meridian.test' },
  ],
  workspace: { id: 't-1', name: 'Customer Support' },
  you_are_asked: true,
};

/** A workflow run that stops at its Ask a Person step, as the engine streams it. */
function pausedRun() {
  vi.mocked(handleFetchAnswerSteaming).mockImplementation(
    async (_q, _signal, _token, _docs, _conv, _prompt, onEvent) => {
      onEvent(
        event({
          type: 'message_id',
          message_id: 'm-1',
          conversation_id: 'c-1',
        }),
      );
      onEvent(
        event({
          type: 'workflow_run',
          workflow_run_id: 'run-1',
          step_total: null,
        }),
      );
      onEvent(
        event({
          type: 'workflow_step',
          node_id: 'read',
          node_type: 'agent',
          node_title: 'Read the request',
          status: 'running',
        }),
      );
      onEvent(
        event({
          type: 'workflow_step',
          node_id: 'read',
          node_type: 'agent',
          node_title: 'Read the request',
          status: 'completed',
        }),
      );
      onEvent(
        event({
          type: 'workflow_step',
          node_id: 'ask',
          node_type: 'ask_person',
          node_title: 'Approve refund over €500',
          status: 'waiting',
          step_index: 2,
          request_id: 'req-1',
        }),
      );
      onEvent(event({ type: 'person_request', request: CARD }));
      onEvent(event({ type: 'id', id: 'c-1' }));
      onEvent(event({ type: 'end' }));
      return undefined as never;
    },
  );
}

describe('a workflow run that stops to ask a person', () => {
  it('ends the turn at the step, with the request on the message', async () => {
    pausedRun();
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'Refund INV-20418' }));

    await store.dispatch(fetchAnswer({ question: 'Refund INV-20418' }));

    const { status, queries } = store.getState().conversation;
    // Nothing generates while it waits: the composer is free, Stop is gone.
    expect(status).toBe('idle');
    const turn = queries[0];
    expect(turn.error).toBeUndefined();
    expect(turn.response ?? '').toBe('');
    expect(turn.workflow_run_id).toBe('run-1');
    expect(turn.workflow?.steps.map((s) => [s.nodeId, s.status])).toEqual([
      ['read', 'completed'],
      ['ask', 'waiting'],
    ]);
    expect(turn.personRequest).toMatchObject({
      id: 'req-1',
      status: 'open',
      title: 'Approve refund over €500',
      you_are_asked: true,
      answers: CARD.answers,
      asked: CARD.asked,
      workspace: CARD.workspace,
    });
  });

  it('shows why the run stopped once the server says it ended at the step', async () => {
    pausedRun();
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'Refund INV-20418' }));
    await store.dispatch(fetchAnswer({ question: 'Refund INV-20418' }));
    const ended = (conversationId: string, requestId = 'req-1') =>
      sseEventReceived({
        id: 'e-1',
        type: 'conversation.request_ended',
        payload: {
          conversation_id: conversationId,
          message_id: 'm-1',
          person_request: {
            ...CARD,
            id: requestId,
            status: 'answered',
            answer: { id: 'approve', label: 'Approve' },
            run_ended: {
              failed_reason: 'payer_out_of_allowance',
              error: 'Out of allowance.',
            },
          },
        },
      } as never);

    // Another chat's, or another request's, leaves this one alone.
    store.dispatch(ended('c-2'));
    store.dispatch(ended('c-1', 'req-9'));
    expect(
      store.getState().conversation.queries[0].personRequest,
    ).toMatchObject({ status: 'open' });

    store.dispatch(ended('c-1'));
    expect(
      store.getState().conversation.queries[0].personRequest,
    ).toMatchObject({
      id: 'req-1',
      status: 'answered',
      run_ended: { failed_reason: 'payer_out_of_allowance' },
    });
  });

  it('keeps only the wait an outside caller is told of', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(
      state,
      setPersonRequest({
        index: 0,
        request: {
          id: 'req-9',
          status: 'open',
          title: 'Approve',
          deadline: null,
        },
      }),
    );
    expect(state.queries[0].personRequest).toEqual({
      id: 'req-9',
      status: 'open',
      title: 'Approve',
      deadline: null,
    });
  });

  it('ignores a request event with nothing in it', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(state, setPersonRequest({ index: 0, request: null }));
    state = reducer(state, setPersonRequest({ index: 3, request: CARD }));
    expect(state.queries[0].personRequest).toBeUndefined();
  });

  it('a retry or an edit of the turn drops its request', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(state, setPersonRequest({ index: 0, request: CARD }));
    state = reducer(state, resendQuery({ index: 0, prompt: 'p2' }));
    expect(state.queries[0].personRequest).toBeUndefined();
  });
});

describe('a turn that stopped to ask a person, reloaded', () => {
  it('reads the card from the stored metadata', () => {
    const query = mapServerQueryToClient({
      prompt: 'Refund INV-20418',
      response: '',
      status: 'complete',
      message_id: 'm-1',
      workflow_run_id: 'run-1',
      metadata: { person_request: CARD, workflow_run_id: 'run-1' },
    });
    expect(query.response).toBe('');
    expect(query.workflow_run_id).toBe('run-1');
    expect(query.personRequest?.id).toBe('req-1');
    expect(query.personRequest?.fields?.[0].key).toBe('refund_amount');
  });

  it('reads the settled record: who answered, the comment, where the run went on', () => {
    const query = mapServerQueryToClient({
      prompt: 'Refund INV-20418',
      response: '',
      status: 'complete',
      metadata: {
        person_request: {
          ...CARD,
          status: 'answered',
          closed_at: '2026-11-29T13:32:00Z',
          answer: { id: 'approve', label: 'Approve' },
          answered_by: { user_id: 'u-dana', label: 'dana@meridian.test' },
          answered_at: '2026-11-29T13:32:00Z',
          comment: 'Billed twice.',
          continued_in: 'm-2',
        },
      },
    });
    expect(query.personRequest).toMatchObject({
      status: 'answered',
      answer: { id: 'approve', label: 'Approve' },
      answered_by: { user_id: 'u-dana', label: 'dana@meridian.test' },
      comment: 'Billed twice.',
      continued_in: 'm-2',
    });
  });

  it('reads a run that ended at the step', () => {
    const query = mapServerQueryToClient({
      prompt: 'p',
      response: '',
      status: 'complete',
      metadata: {
        person_request: {
          ...CARD,
          status: 'answered',
          run_ended: {
            failed_reason: 'payer_left',
            error: 'The person who pays…',
          },
        },
      },
    });
    expect(query.personRequest?.run_ended?.failed_reason).toBe('payer_left');
  });

  it('a message with no request has none', () => {
    const query = mapServerQueryToClient({
      prompt: 'p',
      response: 'hi',
      status: 'complete',
      metadata: {},
    });
    expect(query.personRequest).toBeUndefined();
  });

  it('a tail of the message brings the request it stopped at', () => {
    let state = reducer(
      undefined,
      setConversation([{ prompt: 'p', messageId: 'm-1' }]),
    );
    state = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          status: 'complete',
          response: '',
          person_request: CARD,
          workflow_run_id: 'run-1',
        },
      }),
    );
    expect(state.queries[0].personRequest?.id).toBe('req-1');
    expect(state.queries[0].workflow_run_id).toBe('run-1');
  });
});
