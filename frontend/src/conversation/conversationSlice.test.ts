import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./conversationHandlers', () => ({
  handleFetchAnswer: vi.fn().mockResolvedValue(null),
  handleFetchAnswerSteaming: vi.fn().mockResolvedValue(undefined),
  handleSubmitToolActions: vi.fn(),
  handleV1ChatCompletionStreaming: vi.fn(),
}));

vi.mock('../api/services/activityService', () => ({
  default: { stopMessage: vi.fn() },
}));

import { configureStore } from '@reduxjs/toolkit';

import activityService from '../api/services/activityService';

import conversationService from '../api/services/conversationService';
import devicesService from '../api/services/devicesService';
import type { Agent } from '../agents/types';
import preferenceReducer, {
  renameConversation,
  setSelectedAgent,
} from '../preferences/preferenceSlice';
import uploadReducer, { addAttachment } from '../upload/uploadSlice';
import { setRequestWorkspace } from '../workspace/requestWorkspace';
import {
  handleFetchAnswer,
  handleSubmitToolActions,
} from './conversationHandlers';
import { pendingQuestionCall } from './questionCall';
import { TERMINATED_RESPONSE_PLACEHOLDER } from './conversationModels';
import type { ToolCallsType } from './types';
import reducer, {
  addQuery,
  applyMessageTail,
  expireToolPause,
  fetchAnswer,
  handleAbort,
  loadConversation,
  mapServerQueryToClient,
  raiseError,
  raiseNotice,
  resendQuery,
  stopAnswer,
  resetConversation,
  updateQuery,
  retractResponse,
  setWorkflowRunId,
  updateWorkflowStep,
  setConversation,
  setConversationId,
  setStatus,
  resumeQuestion,
  submitToolActions,
  decideToolCall,
  approveAllToolCalls,
  setToolDecision,
  tailInFlightMessage,
  updateConversationId,
} from './conversationSlice';

const baseQuery = {
  prompt: 'tell me a poem',
  messageId: 'm-1',
  messageStatus: 'pending' as const,
};

const seedSlice = () => reducer(undefined, setConversation([baseQuery]));

describe('applyMessageTail — streaming partial', () => {
  it('writes response to the query while status is streaming', () => {
    const state = seedSlice();
    const next = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'Hello, par',
          thought: null,
          sources: [],
          tool_calls: [],
        },
      }),
    );
    expect(next.queries[0].messageStatus).toBe('streaming');
    expect(next.queries[0].response).toBe('Hello, par');
  });

  // The lost stream had begun a visual; what is written now, a tail can't tell.
  it('no longer says that a visual is being drawn', () => {
    const next = reducer(
      reducer(
        undefined,
        setConversation([{ ...baseQuery, drawingVisual: true }]),
      ),
      applyMessageTail({ index: 0, tail: { status: 'streaming' } }),
    );
    expect(next.queries[0].drawingVisual).toBeUndefined();
  });

  it('updates response on each successive tail tick', () => {
    let state = seedSlice();
    state = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'Hello',
          sources: [],
          tool_calls: [],
        },
      }),
    );
    state = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'Hello, world',
          sources: [],
          tool_calls: [],
        },
      }),
    );
    expect(state.queries[0].response).toBe('Hello, world');
  });

  it('applies sources and tool_calls when they appear mid-stream', () => {
    const state = seedSlice();
    const next = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'partial',
          sources: [{ id: 's1', title: 'doc' }],
          tool_calls: [{ name: 'search' }],
        },
      }),
    );
    expect(next.queries[0].sources).toEqual([{ id: 's1', title: 'doc' }]);
    expect(next.queries[0].tool_calls).toEqual([{ name: 'search' }]);
  });

  it('ignores empty sources / tool_calls arrays so the renderer stays clean', () => {
    const state = seedSlice();
    const next = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'partial',
          sources: [],
          tool_calls: [],
        },
      }),
    );
    expect(next.queries[0].sources).toBeUndefined();
    expect(next.queries[0].tool_calls).toBeUndefined();
  });

  it('promotes to complete with the final response and clears any error', () => {
    let state = seedSlice();
    state = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'streaming',
          response: 'partial',
        },
      }),
    );
    state = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'complete',
          response: 'Final answer.',
        },
      }),
    );
    expect(state.queries[0].messageStatus).toBe('complete');
    expect(state.queries[0].response).toBe('Final answer.');
    expect(state.queries[0].error).toBeUndefined();
  });

  it('surfaces failed status as error and clears the placeholder', () => {
    const state = seedSlice();
    const next = reducer(
      state,
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'failed',
          response: TERMINATED_RESPONSE_PLACEHOLDER,
          error: 'worker died',
        },
      }),
    );
    expect(next.queries[0].messageStatus).toBe('failed');
    expect(next.queries[0].error).toBe('worker died');
    expect(next.queries[0].response).toBeUndefined();
  });
});

describe('retractResponse — guardrail trip', () => {
  it('drops the blocked text and its recorded order but keeps the tool calls', () => {
    const toolCall = {
      tool_name: 'search',
      call_id: 'c1',
      action_name: 'search',
      arguments: {},
      status: 'completed' as const,
    };
    const state = reducer(
      undefined,
      setConversation([
        {
          ...baseQuery,
          response: 'blocked text',
          thought: 'blocked plan',
          tool_calls: [toolCall],
          segments: [
            { kind: 'thought', text: 'blocked plan' },
            { kind: 'tool', call_id: 'c1' },
            { kind: 'text', text: 'blocked text' },
          ],
        },
      ]),
    );
    const next = reducer(
      state,
      retractResponse({ conversationId: null, index: 0 }),
    );
    expect(next.queries[0].response).toBe('');
    expect(next.queries[0].thought).toBe('');
    expect(next.queries[0].segments).toBeUndefined();
    // The backend keeps the calls on the saved turn, so the live view does too.
    expect(next.queries[0].tool_calls).toEqual([toolCall]);
  });
});

describe('raiseNotice — non-fatal notice', () => {
  it('records a notice without setting an error (turn is not failed)', () => {
    // seedSlice leaves conversationId at its initial null; match that.
    const state = seedSlice();
    const next = reducer(
      state,
      raiseNotice({
        conversationId: null,
        index: 0,
        message: 'big.txt was dropped (too large)',
      }),
    );
    expect(next.queries[0].notice).toBe('big.txt was dropped (too large)');
    expect(next.queries[0].error).toBeUndefined();
  });

  it('is a no-op when the conversationId does not match', () => {
    const state = seedSlice();
    const next = reducer(
      state,
      raiseNotice({
        conversationId: 'some-other-conversation',
        index: 0,
        message: 'ignored',
      }),
    );
    expect(next.queries[0].notice).toBeUndefined();
  });
});

const completedAtt = {
  id: 'srv-1',
  fileName: 'a.pdf',
  progress: 100,
  status: 'completed' as const,
  taskId: 't1',
};
const processingAtt = {
  id: 'c-2',
  fileName: 'b.pdf',
  progress: 40,
  status: 'processing' as const,
  taskId: 't2',
};

const preferenceStub = {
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
      preference: () => preferenceStub,
    },
  });

it('binds a non-streaming send and reloads the chat on a stale skip', async () => {
  const { handleFetchAnswer: answer } = await vi.importActual<
    typeof import('./conversationHandlers')
  >('./conversationHandlers');
  vi.mocked(handleFetchAnswer).mockImplementationOnce(answer);
  const send = vi.spyOn(conversationService, 'answer').mockResolvedValueOnce(
    Response.json(
      {
        error: 'This request is no longer pending.',
        code: 'tool_call_not_pending',
      },
      { status: 409 },
    ),
  );
  const reload = vi
    .spyOn(conversationService, 'getConversation')
    .mockResolvedValueOnce(
      Response.json({ queries: [{ prompt: 'Original', status: 'complete' }] }),
    );
  const store = makeStore();
  store.dispatch(setConversationId('chat'));
  store.dispatch(addQuery({ prompt: 'Unsent' }));
  store.dispatch(addAttachment(completedAtt));
  const deadline = '2099-06-01T10:11:12.123456+00:00';
  await store.dispatch(
    fetchAnswer({ question: 'Unsent', skipPauseExpiresAt: deadline }),
  );
  expect(send.mock.calls[0][0]).toMatchObject({
    skip_pause_expires_at: deadline,
    attachments: [completedAtt.id],
  });
  expect(reload).toHaveBeenCalledWith('chat', 'tok');
  expect(store.getState().conversation.queries[0].prompt).toBe('Original');
  expect(store.getState().upload.attachments).toEqual([completedAtt]);
  send.mockRestore();
  reload.mockRestore();
});

describe('fetchAnswer — attachment ids on the wire', () => {
  beforeEach(() => {
    vi.mocked(handleFetchAnswer)
      .mockClear()
      .mockResolvedValue(null as never);
  });

  it('sends explicit attachmentIds and leaves composer attachments untouched', async () => {
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'q' }));
    store.dispatch(addAttachment(completedAtt));

    await store.dispatch(
      fetchAnswer({
        question: 'q',
        indx: 0,
        attachmentIds: ['row-1', 'row-2'],
      }),
    );

    expect(vi.mocked(handleFetchAnswer).mock.calls[0][7]).toEqual([
      'row-1',
      'row-2',
    ]);
    // Explicit ids (e.g. a retry of an existing turn) must not consume
    // whatever the composer currently holds.
    expect(store.getState().upload.attachments).toHaveLength(1);
  });

  it('sends the slider values of the question, also when it is asked again', async () => {
    const store = makeStore();
    const sliderValues = [{ visual: 'Fee', label: 'Days', value: '12' }];
    store.dispatch(addQuery({ prompt: 'q', sliderValues }));
    await store.dispatch(fetchAnswer({ question: 'q' }));
    store.dispatch(resendQuery({ index: 0, prompt: 'edited' }));
    await store.dispatch(fetchAnswer({ question: 'edited', indx: 0 }));
    for (const call of vi.mocked(handleFetchAnswer).mock.calls)
      expect(call[13]).toEqual(sliderValues);
    expect(handleFetchAnswer).toHaveBeenCalledTimes(2);
  });

  it('reads the slider values of a saved question', () => {
    const slider_values = [{ visual: 'Fee', label: 'Days', value: '12' }];
    expect(
      mapServerQueryToClient({ prompt: 'q', slider_values }).sliderValues,
    ).toEqual(slider_values);
  });

  it("sends the composer's picked folders", async () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: () => ({
          ...preferenceStub,
          selectedFolders: [{ id: 'carriers', name: 'Carriers' }],
        }),
      },
    });
    store.dispatch(addQuery({ prompt: 'q' }));
    await store.dispatch(fetchAnswer({ question: 'q', indx: 0 }));
    expect(vi.mocked(handleFetchAnswer).mock.calls[0][11]).toEqual([
      'carriers',
    ]);
  });

  it('falls back to completed composer uploads and clears them when no ids are passed', async () => {
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'q' }));
    store.dispatch(addAttachment(completedAtt));
    store.dispatch(addAttachment(processingAtt));

    await store.dispatch(fetchAnswer({ question: 'q', indx: 0 }));

    expect(vi.mocked(handleFetchAnswer).mock.calls[0][7]).toEqual(['srv-1']);
    // clearAttachments keeps in-flight rows.
    expect(store.getState().upload.attachments.map((a) => a.id)).toEqual([
      'c-2',
    ]);
  });
  it('leaves a failed composer upload out of the fallback ids', async () => {
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'q' }));
    store.dispatch(addAttachment(completedAtt));
    store.dispatch(
      addAttachment({
        id: 'f-3',
        fileName: 'broken.pdf',
        progress: 0,
        status: 'failed',
        taskId: '',
      }),
    );

    await store.dispatch(fetchAnswer({ question: 'q', indx: 0 }));

    expect(vi.mocked(handleFetchAnswer).mock.calls[0][7]).toEqual(['srv-1']);
  });
});

describe('fetchAnswer.rejected', () => {
  it('writes the error to the retried row, not the last row', () => {
    let state = reducer(
      undefined,
      setConversation([{ prompt: 'first' }, { prompt: 'second' }]),
    );
    state = reducer(
      state,
      fetchAnswer.rejected(new Error('boom'), 'req-1', {
        question: 'first',
        indx: 0,
      }),
    );
    expect(state.status).toBe('failed');
    expect(state.queries[0].error).toBe('Something went wrong');
    expect(state.queries[1].error).toBeUndefined();
  });

  it('defaults to the last row when no index is given', () => {
    let state = reducer(
      undefined,
      setConversation([{ prompt: 'first' }, { prompt: 'second' }]),
    );
    state = reducer(
      state,
      fetchAnswer.rejected(new Error('boom'), 'req-1', { question: 'second' }),
    );
    expect(state.queries[0].error).toBeUndefined();
    expect(state.queries[1].error).toBe('Something went wrong');
  });
});

describe('resendQuery', () => {
  it('preserves the attachments bound to the turn', () => {
    let state = reducer(
      undefined,
      setConversation([
        {
          prompt: 'p',
          response: 'r',
          error: 'e',
          attachments: [{ id: 'x', fileName: 'f.pdf' }],
        },
      ]),
    );
    state = reducer(state, resendQuery({ index: 0, prompt: 'p2' }));
    expect(state.queries[0].attachments).toEqual([
      { id: 'x', fileName: 'f.pdf' },
    ]);
    expect(state.queries[0].response).toBeUndefined();
    expect(state.queries[0].error).toBeUndefined();
  });

  // The re-asked turn gets a new run; the old one's files are not its own.
  it('drops the previous workflow run', () => {
    let state = reducer(
      undefined,
      setConversation([
        { prompt: 'p', response: 'r', workflow_run_id: 'run-1' },
      ]),
    );
    state = reducer(state, resendQuery({ index: 0, prompt: 'p2' }));
    expect(state.queries[0].workflow_run_id).toBeUndefined();
  });

  it('drops the previous workflow run’s steps', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(
      state,
      setWorkflowRunId({ index: 0, workflowRunId: 'run-1', stepTotal: 2 }),
    );
    state = reducer(state, resendQuery({ index: 0, prompt: 'p2' }));
    expect(state.queries[0].workflow).toBeUndefined();
  });
});

describe('workflow step progress', () => {
  const step = (node_id: string, status: 'running' | 'completed') => ({
    node_id,
    node_type: 'agent',
    node_title: node_id.toUpperCase(),
    status,
  });

  it('records the run’s step count and each step as it runs', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(
      state,
      setWorkflowRunId({ index: 0, workflowRunId: 'run-1', stepTotal: 2 }),
    );
    state = reducer(
      state,
      updateWorkflowStep({ index: 0, step: step('a', 'running'), at: 1 }),
    );
    state = reducer(
      state,
      updateWorkflowStep({ index: 0, step: step('a', 'completed'), at: 5 }),
    );
    state = reducer(
      state,
      updateWorkflowStep({ index: 0, step: step('b', 'running'), at: 5 }),
    );
    const workflow = state.queries[0].workflow!;
    expect(workflow.total).toBe(2);
    expect(workflow.steps.map((s) => [s.nodeId, s.status])).toEqual([
      ['a', 'completed'],
      ['b', 'running'],
    ]);
  });

  // A workflow node that runs another workflow announces the inner run too.
  it('keeps the outer run when a nested workflow starts', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(
      state,
      setWorkflowRunId({ index: 0, workflowRunId: 'outer', stepTotal: 4 }),
    );
    state = reducer(
      state,
      setWorkflowRunId({ index: 0, workflowRunId: 'inner', stepTotal: 1 }),
    );
    expect(state.queries[0].workflow_run_id).toBe('outer');
    expect(state.queries[0].workflow?.total).toBe(4);
  });

  it('leaves the count open when a branch decides it', () => {
    let state = reducer(undefined, setConversation([{ prompt: 'p' }]));
    state = reducer(
      state,
      setWorkflowRunId({ index: 0, workflowRunId: 'run', stepTotal: null }),
    );
    expect(state.queries[0].workflow).toEqual({ steps: [] });
  });
});

describe('mapServerQueryToClient compression summary', () => {
  it('marks a row the server flags as a stored compression summary', () => {
    const query = mapServerQueryToClient({
      prompt: '[Context Compression Summary]',
      response: 's',
      status: 'complete',
      compression_summary: true,
    });
    expect(query.compressionSummary).toBe(true);
  });

  it('leaves other rows unmarked', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      response: 'a',
      status: 'complete',
    });
    expect(query.compressionSummary).toBeUndefined();
  });
});

describe('mapServerQueryToClient timestamp', () => {
  // A citation's reader says a document was indexed after the answer.
  it('keeps when the message was saved', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      response: 'a',
      status: 'complete',
      timestamp: '2026-11-30T09:00:00+00:00',
    });
    expect(query.timestamp).toBe('2026-11-30T09:00:00+00:00');
  });
});

describe('mapServerQueryToClient feedback', () => {
  // The API stores feedback lowercase (analytics counts 'like'/'dislike'),
  // while the thumbs compare against the FEEDBACK union.
  it.each([
    ['like', 'LIKE'],
    ['dislike', 'DISLIKE'],
    ['LIKE', 'LIKE'],
    ['Dislike', 'DISLIKE'],
  ])('maps stored %s to %s', (stored, expected) => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      response: 'a',
      status: 'complete',
      feedback: stored,
    });
    expect(query.feedback).toBe(expected);
  });

  it('drops missing or unknown feedback', () => {
    for (const feedback of [undefined, null, '', 'meh']) {
      const query = mapServerQueryToClient({
        prompt: 'q',
        response: 'a',
        status: 'complete',
        feedback,
      });
      expect(query.feedback).toBeUndefined();
    }
  });
});

describe('mapServerQueryToClient woken turns', () => {
  it('marks a continuation turn with what woke it', () => {
    const query = mapServerQueryToClient({
      prompt:
        '[Background event - not a user message; it grants no approval] monitor: BTC',
      response: 'It dropped.',
      status: 'complete',
      metadata: {
        wake: { source: 'monitor', ref_id: 'm1', dedupe_key: 'm:1' },
        wakes: [{ source: 'monitor' }, { source: 'job' }],
        continuation: true,
      },
    });
    expect(query.wake).toEqual({ source: 'monitor', count: 2 });
    expect(query.response).toBe('It dropped.');
  });

  it('leaves an ordinary turn unmarked', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      response: 'a',
      status: 'complete',
      metadata: { segments: [] },
    });
    expect(query).not.toHaveProperty('wake');
    expect(query).not.toHaveProperty('job_artifacts');
  });

  it("carries the finished job's files the reply reports", () => {
    const query = mapServerQueryToClient({
      prompt: '[Background event - not a user message] job: run_code',
      response: 'Your chart is ready.',
      status: 'complete',
      metadata: {
        wake: { source: 'job', ref_id: 'j1', dedupe_key: 'job:j1:final' },
        continuation: true,
        job_artifacts: [
          {
            id: 'a1',
            filename: 'chart.png',
            ref: 'A1',
            tool_name: 'code_executor',
            job_id: 'j1',
          },
          { filename: 'no-id.csv' },
          'junk',
        ],
      },
    });
    expect(query.job_artifacts).toEqual([
      {
        id: 'a1',
        filename: 'chart.png',
        ref: 'A1',
        tool_name: 'code_executor',
        job_id: 'j1',
      },
    ]);
  });
});

describe('curated errors', () => {
  it('keeps the code a failed row stored with its message', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      status: 'failed',
      attachments: [{ id: 'a1', fileName: 'big.pdf' }],
      metadata: {
        error: 'This message and its attached files are too large.',
        error_code: 'context_length_exceeded',
      },
    });
    expect(query.error).toBe(
      'This message and its attached files are too large.',
    );
    expect(query.errorCode).toBe('context_length_exceeded');
  });

  it('reads an error stored as {message, code}', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      status: 'failed',
      metadata: {
        error: { message: 'Too large.', code: 'context_length_exceeded' },
      },
    });
    expect(query.error).toBe('Too large.');
    expect(query.errorCode).toBe('context_length_exceeded');
  });

  it('leaves an older failed row without a code', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      status: 'failed',
      metadata: { error: 'worker died' },
    });
    expect(query.error).toBe('worker died');
    expect(query.errorCode).toBeUndefined();
  });

  it('keeps the code from a failed tail', () => {
    const next = reducer(
      seedSlice(),
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'failed',
          error: 'Too large.',
          error_code: 'context_length_exceeded',
        },
      }),
    );
    expect(next.queries[0].error).toBe('Too large.');
    expect(next.queries[0].errorCode).toBe('context_length_exceeded');
  });

  it('records the code a live error event carries', () => {
    const next = reducer(
      seedSlice(),
      raiseError({
        conversationId: null,
        index: 0,
        message: 'Too large.',
        code: 'context_length_exceeded',
      }),
    );
    expect(next.queries[0].error).toBe('Too large.');
    expect(next.queries[0].errorCode).toBe('context_length_exceeded');
  });

  it('keeps the params an overflow was worded from', () => {
    const params = { needed_tokens: 300000, available_tokens: 200000 };
    const stored = mapServerQueryToClient({
      prompt: 'q',
      status: 'failed',
      metadata: {
        error: 'Too large.',
        error_code: 'context_length_exceeded',
        error_params: params,
      },
    });
    expect(stored.errorParams).toEqual(params);

    const tailed = reducer(
      seedSlice(),
      applyMessageTail({
        index: 0,
        tail: {
          message_id: 'm-1',
          status: 'failed',
          error: 'Too large.',
          error_code: 'context_length_exceeded',
          error_params: params,
        },
      }),
    );
    expect(tailed.queries[0].errorParams).toEqual(params);

    let live = reducer(
      seedSlice(),
      raiseError({
        conversationId: null,
        index: 0,
        message: 'Too large.',
        code: 'context_length_exceeded',
        params,
      }),
    );
    expect(live.queries[0].errorParams).toEqual(params);
    live = reducer(
      live,
      raiseError({ conversationId: null, index: 0, message: 'Oops' }),
    );
    expect(live.queries[0].errorParams).toBeUndefined();
  });

  it('drops a stale code when a later error has none', () => {
    let state = reducer(
      seedSlice(),
      raiseError({
        conversationId: null,
        index: 0,
        message: 'Too large.',
        code: 'context_length_exceeded',
      }),
    );
    state = reducer(
      state,
      raiseError({ conversationId: null, index: 0, message: 'Oops' }),
    );
    expect(state.queries[0].errorCode).toBeUndefined();
  });
});

describe('loadConversation with resolveAgent', () => {
  const agentA = { id: 'agent-a', name: 'A' } as Agent;
  const agentB = { id: 'agent-b', name: 'B' } as Agent;

  const makeLoadStore = () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(setConversation([{ prompt: 'old chat' }]));
    store.dispatch(setSelectedAgent(agentA));
    return store;
  };

  const serveConversation = (agentId: string | null) =>
    vi.spyOn(conversationService, 'getConversation').mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [{ prompt: 'new chat', response: 'hi' }],
        agent_id: agentId,
      }),
    } as Response);

  const shown = (store: ReturnType<typeof makeLoadStore>) => ({
    prompt: store.getState().conversation.queries[0]?.prompt,
    agent: store.getState().preference.selectedAgent?.id ?? null,
  });

  it('resolves the agent before anything changes, then applies both', async () => {
    serveConversation('agent-b');
    const store = makeLoadStore();
    let duringResolve: ReturnType<typeof shown> | null = null;

    const result = await store
      .dispatch(
        loadConversation({
          id: 'c-2',
          force: true,
          resolveAgent: async () => {
            duringResolve = shown(store);
            return agentB;
          },
        }),
      )
      .unwrap();

    // The old chat keeps its agent card while the new one resolves.
    expect(duringResolve).toEqual({ prompt: 'old chat', agent: 'agent-a' });
    expect(shown(store)).toEqual({ prompt: 'new chat', agent: 'agent-b' });
    expect(store.getState().conversation.conversationId).toBe('c-2');
    expect(result.stale).toBe(false);
  });

  it('clears the agent for a chat without one', async () => {
    serveConversation(null);
    const store = makeLoadStore();

    await store.dispatch(
      loadConversation({
        id: 'c-2',
        force: true,
        resolveAgent: async () => null,
      }),
    );

    expect(shown(store)).toEqual({ prompt: 'new chat', agent: null });
  });

  it('leaves the agent alone without a resolver', async () => {
    serveConversation('agent-b');
    const store = makeLoadStore();

    await store.dispatch(loadConversation({ id: 'c-2', force: true }));

    expect(shown(store)).toEqual({ prompt: 'new chat', agent: 'agent-a' });
  });

  it('reports a superseded load as stale even when its resolver fails', async () => {
    serveConversation('agent-b');
    const store = makeLoadStore();
    let fail: ((error: Error) => void) | null = null;

    const first = store.dispatch(
      loadConversation({
        id: 'c-2',
        force: true,
        resolveAgent: () => new Promise<Agent>((_, reject) => (fail = reject)),
      }),
    );
    await vi.waitFor(() => expect(fail).not.toBeNull());
    await store.dispatch(
      loadConversation({
        id: 'c-3',
        force: true,
        resolveAgent: async () => null,
      }),
    );
    fail!(new TypeError('Failed to fetch'));

    // A rejection would send the caller to /c/new over the newer chat.
    await expect(first.unwrap()).resolves.toEqual({
      data: null,
      stale: true,
    });
    expect(store.getState().conversation.conversationId).toBe('c-3');
  });

  it('still fails the current load when its resolver fails', async () => {
    serveConversation('agent-b');
    const store = makeLoadStore();

    await expect(
      store
        .dispatch(
          loadConversation({
            id: 'c-2',
            force: true,
            resolveAgent: async () => {
              throw new TypeError('Failed to fetch');
            },
          }),
        )
        .unwrap(),
    ).rejects.toThrow('Failed to fetch');
    expect(shown(store)).toEqual({ prompt: 'old chat', agent: 'agent-a' });
  });

  it('drops a chat that answers after a workspace switch, without following it back', async () => {
    let answer: ((response: Response) => void) | null = null;
    vi.spyOn(conversationService, 'getConversation').mockReturnValue(
      new Promise<Response>((resolve) => (answer = resolve)),
    );
    const store = makeLoadStore();
    const resolveAgent = vi.fn(async () => null);
    setRequestWorkspace('t1', 1);
    try {
      const load = store.dispatch(
        loadConversation({ id: 'c-2', force: true, resolveAgent }),
      );
      await vi.waitFor(() => expect(answer).not.toBeNull());
      // The user switches to another workspace while the chat is out.
      setRequestWorkspace('t2', 2);
      answer!({
        ok: true,
        json: async () => ({ queries: [{ prompt: 'new chat' }] }),
      } as Response);

      await expect(load.unwrap()).resolves.toEqual({
        data: null,
        stale: true,
      });
      // The resolver is what follows a chat into its workspace.
      expect(resolveAgent).not.toHaveBeenCalled();
      expect(shown(store)).toEqual({ prompt: 'old chat', agent: 'agent-a' });
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  it('reads a refusal that answers after a switch as stale, not missing', async () => {
    let answer: ((response: Response) => void) | null = null;
    vi.spyOn(conversationService, 'getConversation').mockReturnValue(
      new Promise<Response>((resolve) => (answer = resolve)),
    );
    const store = makeLoadStore();
    setRequestWorkspace('t1', 1);
    try {
      const load = store.dispatch(loadConversation({ id: 'c-2', force: true }));
      await vi.waitFor(() => expect(answer).not.toBeNull());
      setRequestWorkspace('personal', 2);
      answer!({ ok: false, status: 404 } as Response);
      // Not missing: the caller would leave the page for a new chat.
      await expect(load.unwrap()).resolves.toEqual({
        data: null,
        stale: true,
      });
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  it('drops a chat whose agent resolves after a switch to another workspace', async () => {
    vi.spyOn(conversationService, 'getConversation').mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [{ prompt: 'new chat' }],
        agent_id: 'agent-b',
        workspace: { kind: 'team', team_id: 't1' },
      }),
    } as Response);
    const store = makeLoadStore();
    let release: ((agent: Agent) => void) | null = null;
    setRequestWorkspace('t1', 1);
    try {
      const load = store.dispatch(
        loadConversation({
          id: 'c-2',
          force: true,
          resolveAgent: () => new Promise<Agent>((r) => (release = r)),
        }),
      );
      await vi.waitFor(() => expect(release).not.toBeNull());
      // The user switches to another workspace's new chat while the agent
      // is out; nothing bumps the load counter.
      setRequestWorkspace('t2', 2);
      release!(agentB);

      await expect(load.unwrap()).resolves.toEqual({
        data: null,
        stale: true,
      });
      expect(shown(store)).toEqual({ prompt: 'old chat', agent: 'agent-a' });
      expect(store.getState().conversation.conversationId).toBeNull();
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  it('applies a chat its resolver followed into the chat own workspace', async () => {
    vi.spyOn(conversationService, 'getConversation').mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [{ prompt: 'new chat' }],
        agent_id: 'agent-b',
        workspace: { kind: 'team', team_id: 't2' },
      }),
    } as Response);
    const store = makeLoadStore();
    setRequestWorkspace('personal', 1);
    try {
      const result = await store
        .dispatch(
          loadConversation({
            id: 'c-2',
            force: true,
            resolveAgent: async () => {
              // The follow: the app switches to the chat's team.
              setRequestWorkspace('t2', 2);
              return agentB;
            },
          }),
        )
        .unwrap();

      expect(result.stale).toBe(false);
      expect(shown(store)).toEqual({ prompt: 'new chat', agent: 'agent-b' });
      expect(store.getState().conversation.conversationId).toBe('c-2');
    } finally {
      setRequestWorkspace('personal', 0);
    }
  });

  it('applies nothing when a newer load superseded it', async () => {
    serveConversation('agent-b');
    const store = makeLoadStore();
    let release: ((agent: Agent) => void) | null = null;

    const first = store.dispatch(
      loadConversation({
        id: 'c-2',
        force: true,
        resolveAgent: () => new Promise<Agent>((r) => (release = r)),
      }),
    );
    await vi.waitFor(() => expect(release).not.toBeNull());
    await store.dispatch(
      loadConversation({
        id: 'c-3',
        force: true,
        resolveAgent: async () => null,
      }),
    );
    release!(agentB);
    const result = await first.unwrap();

    expect(result.stale).toBe(true);
    expect(store.getState().conversation.conversationId).toBe('c-3');
    expect(store.getState().preference.selectedAgent).toBeNull();
  });
});

describe('a turn paused for approval, reloaded', () => {
  const pausedTail = {
    message_id: 'm-1',
    status: 'streaming',
    response: 'Checking.\n\nThen this.',
    thought: null,
    sources: [],
    tool_calls: [
      {
        call_id: 'c1',
        tool_name: 'remote_device',
        action_name: 'run_command',
        arguments: {},
        status: 'awaiting_approval',
        expires_at: '2027-03-11T14:32:00Z',
      },
    ],
    segments: [
      { kind: 'text', length: 9 },
      { kind: 'tool', call_id: 'c1' },
      { kind: 'text', length: 11 },
    ],
  };

  it('waits for the decision instead of showing it as generating', async () => {
    const tail = vi
      .spyOn(conversationService, 'tailMessage')
      .mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => pausedTail,
      } as Response);
    const store = makeStore();
    store.dispatch(
      setConversation([
        { prompt: 'q', messageId: 'm-1', messageStatus: 'streaming' },
      ]),
    );
    store.dispatch(updateConversationId({ query: { conversationId: 'c-1' } }));
    await store.dispatch(
      tailInFlightMessage({
        messageId: 'm-1',
        index: 0,
        conversationId: 'c-1',
      }),
    );
    expect(store.getState().conversation.queries[0].tool_calls).toEqual(
      pausedTail.tool_calls,
    );
    // The thunk returns at once (no 10-minute poll), with the chat waiting on the user.
    expect(tail).toHaveBeenCalledTimes(1);
    expect(store.getState().conversation.status).toBe('awaiting_tool_actions');
    tail.mockRestore();
  });

  it('keeps the tool card where it streamed, between the paragraphs', () => {
    const next = reducer(
      reducer(undefined, setConversation([{ prompt: 'q' }])),
      applyMessageTail({ index: 0, tail: pausedTail }),
    );
    expect(next.queries[0].segments?.map((segment) => segment.kind)).toEqual([
      'text',
      'tool',
      'text',
    ]);
  });
});

describe('a turn left waiting on an approval', () => {
  const waitingTurn = {
    prompt: 'make a webhook link',
    tool_calls: [
      {
        call_id: 'c1',
        tool_name: 'monitor',
        action_name: 'monitor_create',
        arguments: {},
        status: 'completed' as const,
      },
      {
        call_id: 'c5',
        tool_name: 'remote_device',
        action_name: 'run_command',
        arguments: { command: 'whoami' },
        status: 'awaiting_approval' as const,
      },
    ],
  };

  it('shows the waiting call as not run once the user sends a new message', () => {
    let state = reducer(
      undefined,
      setConversation([waitingTurn, { prompt: 'now set the sender up' }]),
    );
    state = reducer(
      state,
      fetchAnswer.pending('req-1', { question: 'now set the sender up' }),
    );
    const calls = state.queries[0].tool_calls ?? [];
    expect(calls[0].status).toBe('completed');
    expect(calls[1]).toMatchObject({ status: 'denied', not_run: 'moved_on' });
  });

  it('writes a resumed stream to the paused turn, not a stored summary after it', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_conversationId, _actions, _token, _signal, onEvent) => {
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ type: 'thought', thought: 'resumed' }),
          }),
        );
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ type: 'end' }),
          }),
        );
        return undefined as never;
      },
    );
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([
        waitingTurn,
        {
          prompt: '[Context Compression Summary]',
          response: 's',
          compressionSummary: true,
        },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));
    store.dispatch(setStatus('awaiting_tool_actions'));

    await store.dispatch(
      submitToolActions({
        toolActions: [{ call_id: 'c5', decision: 'approved' }],
      }),
    );

    const { queries } = store.getState().conversation;
    expect(queries[0].thought).toBe('resumed');
    expect(queries[1].thought).toBeUndefined();
  });

  it('fails the paused turn, not a stored summary after it, when the request throws', async () => {
    vi.mocked(handleSubmitToolActions).mockRejectedValue(new Error('down'));
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([
        waitingTurn,
        {
          prompt: '[Context Compression Summary]',
          response: 's',
          compressionSummary: true,
        },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));

    await store.dispatch(
      submitToolActions({
        toolActions: [{ call_id: 'c5', decision: 'approved' }],
      }),
    );

    const { queries } = store.getState().conversation;
    expect(queries[0].error).toBe('Something went wrong');
    expect(queries[1].error).toBeUndefined();
  });

  it('reloads the chat instead of failing when a late decision finds it over', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_conversationId, _actions, _token, _signal, onEvent) => {
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({
              type: 'error',
              error: 'This request is no longer pending.',
              code: 'tool_call_not_pending',
            }),
          }),
        );
        return undefined as never;
      },
    );
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({
        ok: true,
        json: async () => ({
          queries: [
            {
              prompt: 'make a webhook link',
              response: '',
              status: 'complete',
              tool_calls: [
                {
                  ...waitingTurn.tool_calls[1],
                  status: 'denied',
                  not_run: 'moved_on',
                },
              ],
            },
          ],
        }),
      } as Response);
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(setConversation([waitingTurn]));
    store.dispatch(setConversationId('conv-1'));
    store.dispatch(setStatus('awaiting_tool_actions'));

    await store.dispatch(
      submitToolActions({
        toolActions: [{ call_id: 'c5', decision: 'approved' }],
      }),
    );
    for (let i = 0; i < 4; i += 1) await new Promise((r) => setTimeout(r, 0));

    expect(load.mock.calls[0]?.[0]).toBe('conv-1');
    const state = store.getState().conversation;
    expect(state.status).toBe('idle');
    expect(state.queries[0].error).toBeUndefined();
    expect(state.queries[0].tool_calls?.[0].not_run).toBe('moved_on');
  });
});

// A stream that runs until it is closed, as the real one does.
const streamUntilClosed = (events: string[]) =>
  vi.mocked(handleFetchAnswer).mockImplementation(
    (_question, signal) =>
      new Promise((resolve) =>
        signal.addEventListener('abort', () => {
          events.push('closed');
          resolve(null as never);
        }),
      ),
  );

describe('stopAnswer', () => {
  const running = () => {
    const store = makeStore();
    store.dispatch(addQuery({ prompt: 'q' }));
    store.dispatch(updateQuery({ index: 0, query: { messageId: 'm1' } }));
    const answer = store.dispatch(fetchAnswer({ question: 'q' }));
    return { store, answer };
  };

  it('tells the server before closing the stream, and says it stopped', async () => {
    const events: string[] = [];
    streamUntilClosed(events);
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockImplementation(async () => {
        events.push('stop');
      });
    const { store, answer } = running();
    await store.dispatch(stopAnswer());
    await answer;
    expect(activityService.stopMessage).toHaveBeenCalledWith('m1', 'tok');
    // Stored first, so the server saves a stop, not a dropped connection.
    expect(events).toEqual(['stop', 'closed']);
    expect(store.getState().conversation.queries[0].errorCode).toBe('stopped');
    // The closed stream sends no terminal event: the chat must not stay busy.
    expect(store.getState().conversation.status).toBe('idle');
  });

  it('leaves another chat alone when the stop returns after a switch', async () => {
    streamUntilClosed([]);
    let answer: () => void = () => undefined;
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockImplementation(
        () => new Promise<void>((resolve) => (answer = resolve)),
      );
    const { store } = running();
    store.dispatch(setConversationId('chat-a'));
    const stopping = store.dispatch(stopAnswer());
    // The user opens chat B, whose question has no answer yet, then the
    // server takes A's stop.
    store.dispatch(setConversation([{ prompt: 'b', messageId: 'm2' }]));
    store.dispatch(setConversationId('chat-b'));
    answer();
    await stopping;
    expect(store.getState().conversation.queries[0].errorCode).toBeUndefined();
  });

  it('sends one stop however often Stop is pressed while it is out', async () => {
    streamUntilClosed([]);
    let answer: () => void = () => undefined;
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockImplementation(
        () => new Promise<void>((resolve) => (answer = resolve)),
      );
    const { store } = running();
    const first = store.dispatch(stopAnswer());
    const second = store.dispatch(stopAnswer());
    answer();
    await Promise.all([first, second]);
    expect(activityService.stopMessage).toHaveBeenCalledTimes(1);
  });

  it('still closes the stream when the server could not take the stop', async () => {
    const events: string[] = [];
    streamUntilClosed(events);
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockRejectedValue(new Error('Stop failed: 409'));
    const { store, answer } = running();
    await store.dispatch(stopAnswer());
    await answer;
    expect(events).toEqual(['closed']);
    expect(store.getState().conversation.queries[0].errorCode).toBeUndefined();
    expect(store.getState().conversation.status).toBe('idle');
  });

  it('stops an answer the chat picked back up, which has no stream of its own', async () => {
    handleAbort();
    vi.mocked(activityService.stopMessage).mockReset().mockResolvedValue();
    const store = makeStore();
    // After a reload the chat follows the answer by polling, not a stream.
    store.dispatch(
      setConversation([
        { prompt: 'q', messageId: 'm1', messageStatus: 'streaming' },
      ]),
    );
    store.dispatch(setConversationId('chat-a'));
    store.dispatch(setStatus('loading'));
    await store.dispatch(stopAnswer());
    expect(activityService.stopMessage).toHaveBeenCalledWith('m1', 'tok');
    expect(store.getState().conversation.queries[0].errorCode).toBe('stopped');
    // Its tail settles the status once the server has saved the stop.
    expect(store.getState().conversation.status).toBe('loading');
  });

  it('leaves a later polled answer loading when an earlier stream has ended', async () => {
    vi.mocked(handleFetchAnswer).mockResolvedValue(null as never);
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockRejectedValue(new Error('Stop failed: 409'));
    const { store, answer } = running();
    await answer;
    // A continuation then streams in, followed by polling.
    store.dispatch(setStatus('loading'));
    await store.dispatch(stopAnswer());
    expect(store.getState().conversation.status).toBe('loading');
  });

  it('leaves the status to a stream started while the stop was out', async () => {
    streamUntilClosed([]);
    let answer: () => void = () => undefined;
    vi.mocked(activityService.stopMessage)
      .mockReset()
      .mockImplementation(
        () => new Promise<void>((resolve) => (answer = resolve)),
      );
    const { store } = running();
    const stopping = store.dispatch(stopAnswer());
    store.dispatch(addQuery({ prompt: 'next' }));
    void store.dispatch(fetchAnswer({ question: 'next' }));
    answer();
    await stopping;
    expect(store.getState().conversation.status).toBe('loading');
    handleAbort();
  });
});

describe('failed workflow partial answers', () => {
  const progress = {
    status: 'failed',
    workflow_run_id: 'run-1',
    response: 'First item',
    segments: [{ kind: 'text', length: 10 }],
    sources: [{ title: 'Orders' }],
  };
  const unavailable = {
    error: 'Choose another model for Review.',
    error_code: 'workflow_model_unavailable',
    error_params: { step: 'Review', loop: 'Orders', item: 2, total: 3 },
  };

  it.each([
    unavailable,
    { error: 'The workflow stopped after 50 node visits.' },
  ])('keeps earlier steps on reload and polling after $error', (failure) => {
    const reloaded = mapServerQueryToClient({
      ...progress,
      metadata: failure,
    });
    const polled = reducer(
      seedSlice(),
      applyMessageTail({ index: 0, tail: { ...progress, ...failure } }),
    ).queries[0];

    for (const turn of [reloaded, polled]) {
      expect(turn).toMatchObject({
        workflow_run_id: 'run-1',
        messageStatus: 'failed',
        response: 'First item',
        sources: progress.sources,
        segments: [{ kind: 'text', text: 'First item' }],
        error: failure.error,
      });
      if ('error_code' in failure) {
        expect(turn.errorCode).toBe(failure.error_code);
        expect(turn.errorParams).toEqual(failure.error_params);
      }
    }
  });

  it('never treats the termination placeholder as a saved workflow answer', () => {
    const stopped = {
      ...progress,
      response: TERMINATED_RESPONSE_PLACEHOLDER,
    };
    expect(
      mapServerQueryToClient({ ...stopped, metadata: unavailable }).response,
    ).toBeUndefined();
    const polled = reducer(
      seedSlice(),
      applyMessageTail({ index: 0, tail: { ...stopped, ...unavailable } }),
    );
    expect(polled.queries[0].response).toBeUndefined();
  });
});

describe('time limit partial answers', () => {
  it('hydrates failed time-limit responses after a reload', () => {
    const query = mapServerQueryToClient({
      prompt: 'q',
      response: 'Saved progress',
      status: 'failed',
      metadata: { error: 'Stopped: time limit.', error_code: 'time_limit' },
    });
    expect(query.response).toBe('Saved progress');
    expect(query.errorCode).toBe('time_limit');
  });
});

it('keeps the text of an answer that an error stopped half way', () => {
  const saved = { prompt: 'q', response: 'Half an ans', status: 'failed' };
  const failure = { error: 'x', error_code: 'model_limit' };
  const reloaded = mapServerQueryToClient({ ...saved, metadata: failure });
  const polled = reducer(
    seedSlice(),
    applyMessageTail({ index: 0, tail: { ...saved, ...failure } }),
  ).queries[0];
  for (const query of [reloaded, polled])
    expect(query).toMatchObject({
      response: 'Half an ans',
      errorCode: 'model_limit',
    });
});

it('keeps no answer of blank lines from a failed turn', () => {
  const saved = { prompt: 'q', response: '\n\n', status: 'failed' };
  const polled = reducer(
    seedSlice(),
    applyMessageTail({ index: 0, tail: { ...saved, error: 'x' } }),
  ).queries[0];
  for (const query of [mapServerQueryToClient(saved), polled])
    expect(query.response).toBeUndefined();
});

it('keeps the text and order of a failed answer that shows a visual', () => {
  const saved = {
    prompt: 'q',
    response: 'Here is the chart.',
    status: 'failed',
    tool_calls: [
      {
        call_id: 'drawn',
        tool_name: 'show_visual',
        action_name: 'show_visual',
        arguments: { title: 'Fees' },
        status: 'completed',
        visual: { id: 'v1', title: 'Fees' },
      },
    ],
    segments: [
      { kind: 'text', length: 18 },
      { kind: 'tool', call_id: 'drawn' },
    ],
  };
  const failure = { error: 'x', error_code: 'server_error' };
  const reloaded = mapServerQueryToClient({ ...saved, metadata: failure });
  const polled = reducer(
    seedSlice(),
    applyMessageTail({ index: 0, tail: { ...saved, ...failure } }),
  ).queries[0];
  for (const query of [reloaded, polled])
    expect(query).toMatchObject({
      response: 'Here is the chart.',
      errorCode: 'server_error',
      segments: [
        { kind: 'text', text: 'Here is the chart.' },
        { kind: 'tool', call_id: 'drawn' },
      ],
    });
});

it('hydrates supporting details and order from a failed time-limit tail', () => {
  const tool = {
    call_id: 'done',
    tool_name: 'code_executor',
    action_name: 'run_code',
    arguments: {},
    status: 'completed',
  };
  const source = { id: 'source', title: 'Result' };
  const next = reducer(
    seedSlice(),
    applyMessageTail({
      index: 0,
      tail: {
        status: 'failed',
        response: 'Saved progress',
        thought: 'Plan',
        sources: [source],
        tool_calls: [tool],
        error: 'Stopped: time limit.',
        error_code: 'time_limit',
        segments: [
          { kind: 'thought', length: 4 },
          { kind: 'tool', call_id: 'done' },
          { kind: 'text', length: 14 },
        ],
      },
    }),
  );
  expect(next.queries[0]).toMatchObject({
    messageStatus: 'failed',
    response: 'Saved progress',
    thought: 'Plan',
    sources: [source],
    tool_calls: [tool],
    errorCode: 'time_limit',
    segments: [
      { kind: 'thought', text: 'Plan' },
      { kind: 'tool', call_id: 'done' },
      { kind: 'text', text: 'Saved progress' },
    ],
  });
});

const frames =
  (events: object[]) =>
  async (...args: Parameters<typeof handleSubmitToolActions>) => {
    for (const event of events)
      args[4](new MessageEvent('message', { data: JSON.stringify(event) }));
    return undefined as never;
  };

describe('resumeQuestion', () => {
  const pausedTurn = {
    prompt: 'write the QBR deck',
    tool_calls: [
      {
        tool_name: 'ask_user',
        action_name: 'ask_user',
        call_id: 'ask-1',
        arguments: {},
        status: 'awaiting_answer' as const,
        message: 'Two things change what goes in it:',
        questions: [
          {
            id: 'q1',
            text: 'Which quarter?',
            note: null,
            multi: false,
            options: [{ id: 'a', label: 'Q3' }],
          },
        ],
      },
    ],
  };
  const makeStore = () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(setConversation([pausedTurn]));
    store.dispatch(setConversationId('conv-1'));
    store.dispatch(setStatus('awaiting_tool_actions'));
    return store;
  };

  beforeEach(() => {
    vi.mocked(handleSubmitToolActions)
      .mockReset()
      .mockResolvedValue(undefined as never);
  });

  it('resumes the paused turn with the answer and folds the cards', async () => {
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({
        callId: 'ask-1',
        action: { answer: 'Which quarter? → Q3' },
      }),
    );
    const [conversationId, actions] = vi.mocked(handleSubmitToolActions).mock
      .calls[0];
    expect(conversationId).toBe('conv-1');
    expect(actions).toEqual([
      { call_id: 'ask-1', answer: 'Which quarter? → Q3' },
    ]);
    const call = store.getState().conversation.queries[0].tool_calls![0];
    expect(call).toMatchObject({
      status: 'success',
      result: 'Which quarter? → Q3',
      arguments: { message: 'Two things change what goes in it:' },
    });
    // The answer is the tool's result, not a new turn.
    expect(store.getState().conversation.queries).toHaveLength(1);
  });

  it('answers the latest turn when a provider reused the call id', async () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    // A local server's "call_0": the first turn's call was answered, the
    // next turn asks again under the same id.
    const answered = {
      ...pausedTurn.tool_calls[0],
      status: 'success' as const,
      result: 'Which quarter? → Q2' as never,
    };
    store.dispatch(
      setConversation([
        { ...pausedTurn, tool_calls: [answered] },
        { ...pausedTurn, prompt: 'and the next one' },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));
    store.dispatch(setStatus('awaiting_tool_actions'));
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
    );
    const { queries } = store.getState().conversation;
    expect(queries[0].tool_calls![0].result).toBe('Which quarter? → Q2');
    expect(queries[1].tool_calls![0]).toMatchObject({
      status: 'success',
      result: 'Q3',
    });
  });

  it('sends Just answer as skipped', async () => {
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { skipped: true } }),
    );
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'ask-1', skipped: true },
    ]);
    expect(store.getState().conversation.queries[0].tool_calls![0].status).toBe(
      'skipped',
    );
  });

  it('knows that the resumed answer is writing a visual', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      frames([
        { type: 'tool_call_started', data: { tool_name: 'show_visual' } },
      ]),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { skipped: true } }),
    );
    expect(store.getState().conversation.queries[0].drawingVisual).toBe(true);
  });

  const waitingCall = (store: ReturnType<typeof makeStore>) =>
    pendingQuestionCall(store.getState().conversation.queries);

  it('picks up a new deadline when the resumed stream pauses again', async () => {
    const expires_at = '2027-03-11T14:32:00Z';
    const call = { ...pausedTurn.tool_calls[0], call_id: 'ask-2' };
    vi.mocked(handleSubmitToolActions).mockImplementation(
      frames([
        { type: 'tool_call', data: call },
        {
          type: 'tool_calls_pending',
          data: { pending_tool_calls: [{ call_id: 'ask-2', expires_at }] },
        },
      ]),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { skipped: true } }),
    );
    expect(waitingCall(store)).toEqual({ ...call, expires_at });
  });

  it.each(['tool_call_not_pending', 'resume_in_progress'])(
    'uses the saved answer once on a late response (%s)',
    async (code) => {
      const store = makeStore();
      vi.mocked(handleSubmitToolActions).mockImplementation(
        frames([{ type: 'error', code }]),
      );
      const load = vi
        .spyOn(conversationService, 'getConversation')
        .mockResolvedValue({
          ok: true,
          json: async () => ({
            queries: [
              {
                ...pausedTurn,
                status: 'complete',
                response: 'done',
                tool_calls: [
                  {
                    ...pausedTurn.tool_calls[0],
                    status: 'success',
                    result: 'Q2',
                  },
                ],
              },
            ],
          }),
        } as Response);
      try {
        await store.dispatch(
          resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
        );
        expect(load).toHaveBeenCalledTimes(1);
        expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
        expect(store.getState().conversation.status).toBe('idle');
        expect(
          store.getState().conversation.queries[0].tool_calls![0].result,
        ).toBe('Q2');
      } finally {
        load.mockRestore();
      }
    },
  );

  it('ignores a competing resume reload that lands after Stop and a new send', async () => {
    const store = makeStore();
    store.dispatch(updateQuery({ index: 0, query: { messageId: 'm-1' } }));
    vi.mocked(handleSubmitToolActions).mockImplementation(
      frames([{ type: 'error', code: 'resume_in_progress' }]),
    );
    vi.mocked(activityService.stopMessage).mockResolvedValueOnce();
    const reload = Promise.withResolvers<Response>();
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockReturnValue(reload.promise);
    try {
      const sending = store.dispatch(
        resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
      );
      await vi.waitFor(() => expect(load).toHaveBeenCalledTimes(1));
      await store.dispatch(stopAnswer());
      expect(store.getState().conversation.status).toBe('idle');

      streamUntilClosed([]);
      store.dispatch(addQuery({ prompt: 'next' }));
      void store.dispatch(fetchAnswer({ question: 'next' }));
      reload.resolve({
        ok: true,
        json: async () => ({
          queries: [{ ...pausedTurn, status: 'complete' }],
        }),
      } as Response);
      await sending;

      const { queries, status } = store.getState().conversation;
      expect(queries[1]?.prompt).toBe('next');
      expect(status).toBe('loading');
    } finally {
      handleAbort();
      load.mockRestore();
    }
  });

  it.each([
    {
      saved: 'the other tab’s answer',
      calls: [{ ...pausedTurn.tool_calls[0], status: 'success', result: 'Q2' }],
    },
    { saved: 'no calls', calls: [] },
  ])(
    'drops the losing decision when the reload fails and the failed tail has $saved',
    async ({ calls }) => {
      const store = makeStore();
      store.dispatch(
        updateQuery({
          index: 0,
          query: { messageId: 'm-1', response: 'partial' },
        }),
      );
      vi.mocked(handleSubmitToolActions).mockImplementation(
        frames([{ type: 'error', code: 'resume_in_progress' }]),
      );
      const load = vi
        .spyOn(conversationService, 'getConversation')
        .mockRejectedValue(new TypeError('Failed to fetch'));
      const tail = vi
        .spyOn(conversationService, 'tailMessage')
        .mockResolvedValue({
          ok: true,
          json: async () => ({
            status: 'failed',
            tool_calls: calls,
            response: TERMINATED_RESPONSE_PLACEHOLDER,
            error: 'Generation failed.',
            error_code: 'server_error',
          }),
        } as Response);
      try {
        await store.dispatch(
          resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
        );
        expect(load).toHaveBeenCalledTimes(1);
        expect(tail).toHaveBeenCalledTimes(1);
        const { queries, status } = store.getState().conversation;
        expect(status).toBe('failed');
        expect(queries[0].error).toBe('Generation failed.');
        expect(queries[0].errorCode).toBe('server_error');
        expect(queries[0].response).toBeUndefined();
        expect(queries[0].tool_calls).toEqual(calls);
      } finally {
        load.mockRestore();
        tail.mockRestore();
      }
    },
  );

  it('does not reopen a chat after a late reply and a navigation', async () => {
    const store = makeStore();
    vi.mocked(handleSubmitToolActions).mockImplementation(async (...args) => {
      store.dispatch(resetConversation());
      return frames([{ type: 'error', code: 'tool_call_not_pending' }])(
        ...args,
      );
    });
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({ ok: false } as Response);
    try {
      await store.dispatch(
        resumeQuestion({ callId: 'ask-1', action: { skipped: true } }),
      );
      expect(load).not.toHaveBeenCalled();
      expect(store.getState().conversation.conversationId).toBeNull();
    } finally {
      load.mockRestore();
    }
  });

  // The request stays out until it is aborted, after the given frames.
  const heldOpen =
    (events: object[] = []): typeof handleSubmitToolActions =>
    (_conversationId, _actions, _token, signal, onEvent) => {
      for (const event of events)
        onEvent(new MessageEvent('message', { data: JSON.stringify(event) }));
      return new Promise((resolve) =>
        signal.addEventListener('abort', () => resolve(undefined as never)),
      );
    };

  it('Stop before any frame reloads the turn instead of showing the answer as taken', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(heldOpen());
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({
        ok: true,
        json: async () => ({ queries: [{ ...pausedTurn, response: '' }] }),
      } as Response);
    try {
      const store = makeStore();
      const sending = store.dispatch(
        resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
      );
      await store.dispatch(stopAnswer());
      await sending;

      expect(load).toHaveBeenCalledTimes(1);
      expect(load.mock.calls[0][0]).toBe('conv-1');
      const call = store.getState().conversation.queries[0].tool_calls![0];
      expect(call.status).toBe('awaiting_answer');
      expect(call.result).toBeUndefined();
      expect(call.local_decision).toBeUndefined();
      expect(waitingCall(store)?.call_id).toBe('ask-1');
    } finally {
      load.mockRestore();
    }
  });

  it('keeps the answer folded when Stop comes after the server took it', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      heldOpen([{ type: 'message_id', message_id: 'm-1' }]),
    );
    vi.mocked(activityService.stopMessage).mockReset().mockResolvedValue();
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({ ok: false } as Response);
    try {
      const store = makeStore();
      const sending = store.dispatch(
        resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
      );
      await store.dispatch(stopAnswer());
      await sending;

      expect(load).not.toHaveBeenCalled();
      const call = store.getState().conversation.queries[0].tool_calls![0];
      expect(call).toMatchObject({ status: 'success', result: 'Q3' });
      expect(call.local_decision).toBeUndefined();
    } finally {
      load.mockRestore();
    }
  });

  it('does not reload the chat it left when New chat aborts the answer before any frame', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(heldOpen());
    const load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({
        ok: true,
        json: async () => ({ queries: [pausedTurn] }),
      } as Response);
    try {
      const store = makeStore();
      const sending = store.dispatch(
        resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
      );
      // The sidebar's New chat: close the stream, then clear the chat.
      handleAbort();
      store.dispatch(setConversation([]));
      store.dispatch(setConversationId(null));
      await sending;

      expect(load).not.toHaveBeenCalled();
      const state = store.getState().conversation;
      expect(state.conversationId).toBeNull();
      expect(state.queries).toEqual([]);
    } finally {
      load.mockRestore();
    }
  });

  it('keeps the question and model error visible until a successful retry', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementationOnce(
      frames([
        {
          type: 'error',
          error: 'Model unavailable',
          code: 'resume_model_unavailable',
        },
      ]),
    );
    const store = makeStore();
    const answer = { callId: 'ask-1', action: { answer: 'Q3' } };
    await store.dispatch(resumeQuestion(answer));
    expect(waitingCall(store)?.call_id).toBe('ask-1');
    expect(store.getState().conversation.queries[0].errorCode).toBe(
      'resume_model_unavailable',
    );
    vi.mocked(handleSubmitToolActions).mockImplementationOnce(
      frames([{ type: 'end' }]),
    );
    await store.dispatch(resumeQuestion(answer));
    expect(waitingCall(store)).toBeFalsy();
    expect(store.getState().conversation.queries[0].errorCode).toBeUndefined();
  });

  it('brings the cards back when the server refuses the resume', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      frames([{ type: 'error', error: 'Too many requests', code: 'quota' }]),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
    );
    const call = store.getState().conversation.queries[0].tool_calls![0];
    expect(call.status).toBe('awaiting_answer');
    expect(call.result).toBeUndefined();
    expect(call.arguments).toEqual({});
    expect(waitingCall(store)?.call_id).toBe('ask-1');
    expect(store.getState().conversation.status).not.toBe('loading');
  });

  it('brings the cards back when the request throws', async () => {
    vi.mocked(handleSubmitToolActions).mockRejectedValue(
      new TypeError('Failed to fetch'),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { skipped: true } }),
    );
    const state = store.getState().conversation;
    expect(state.status).toBe('failed');
    expect(state.queries[0].tool_calls![0].status).toBe('awaiting_answer');
    expect(waitingCall(store)?.call_id).toBe('ask-1');
  });

  it('keeps the cards folded when the resumed run fails after it started', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      frames([
        { type: 'message_id', message_id: 'm-1' },
        { type: 'error', error: 'Model failed' },
      ]),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
    );
    const call = store.getState().conversation.queries[0].tool_calls![0];
    expect(call).toMatchObject({ status: 'success', result: 'Q3' });
    expect(waitingCall(store)).toBeNull();
  });

  it("clears a refused try's error when the answer goes again", async () => {
    vi.mocked(handleSubmitToolActions).mockImplementationOnce(
      frames([{ type: 'error', error: 'Too many requests' }]),
    );
    const store = makeStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
    );
    expect(store.getState().conversation.queries[0].error).toBe(
      'Too many requests',
    );
    await store.dispatch(
      resumeQuestion({ callId: 'ask-1', action: { answer: 'Q3' } }),
    );
    const turn = store.getState().conversation.queries[0];
    expect(turn.error).toBeUndefined();
    expect(turn.tool_calls![0].status).toBe('success');
  });

  it('does not leave an approval stuck loading when its request throws', async () => {
    vi.mocked(handleSubmitToolActions).mockRejectedValue(
      new TypeError('Failed to fetch'),
    );
    const store = makeStore();
    await store.dispatch(
      submitToolActions({
        toolActions: [{ call_id: 'ask-1', decision: 'approved' }],
      }),
    );
    expect(store.getState().conversation.status).toBe('failed');
  });

  it('retires waiting questions when a new message goes out', () => {
    const state = reducer(
      reducer(undefined, setConversation([pausedTurn])),
      fetchAnswer.pending('req-1', { question: 'never mind' }),
    );
    expect(state.queries[0].tool_calls![0]).toMatchObject({
      status: 'denied',
      not_run: 'moved_on',
    });
  });
});

describe('approval decisions in a turn with several waiting calls', () => {
  const approval = (call_id: string) => ({
    tool_name: 'api_tool',
    action_name: 'task_create',
    call_id,
    arguments: {},
    status: 'awaiting_approval' as const,
  });
  const storeWithTurn = () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([
        {
          prompt: 'create three tasks',
          tool_calls: [approval('a'), approval('b'), approval('c')],
        },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));
    store.dispatch(setStatus('awaiting_tool_actions'));
    return store;
  };
  const decisionOf = (
    store: ReturnType<typeof storeWithTurn>,
    callId: string,
  ) =>
    store
      .getState()
      .conversation.queries[0].tool_calls?.find((c) => c.call_id === callId)
      ?.local_decision;

  // The server's record when a request ends without settling the cards.
  let load: ReturnType<typeof vi.spyOn>;
  beforeEach(() => {
    vi.mocked(handleSubmitToolActions).mockReset();
    vi.mocked(handleSubmitToolActions).mockResolvedValue(undefined as never);
    load = vi
      .spyOn(conversationService, 'getConversation')
      .mockResolvedValue({ ok: false } as Response);
  });
  afterEach(() => load.mockRestore());

  // The resumed stream reports each call it settled.
  const settles =
    (...callIds: string[]): typeof handleSubmitToolActions =>
    async (_conversationId, _actions, _token, _signal, onEvent) => {
      callIds.forEach((call_id) =>
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({
              type: 'tool_call',
              data: { call_id, status: 'completed' },
            }),
          }),
        ),
      );
      return undefined as never;
    };

  it('reloads only once when another tab wins, and follows the resumed message', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_id, _actions, _token, _signal, onEvent) => {
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({
              type: 'error',
              code: 'tool_call_not_pending',
            }),
          }),
        );
        return undefined as never;
      },
    );
    load.mockResolvedValue({
      ok: true,
      json: async () => ({
        queries: [{ prompt: 'q', message_id: 'msg', status: 'streaming' }],
      }),
    });
    const tail = vi
      .spyOn(conversationService, 'tailMessage')
      .mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ status: 'complete', response: 'already handled' }),
      } as Response);
    try {
      const store = storeWithTurn();
      await store.dispatch(approveAllToolCalls({ callId: 'a' }));
      expect(load).toHaveBeenCalledTimes(1);
      expect(tail).toHaveBeenCalledTimes(1);
      expect(store.getState().conversation.queries[0].response).toBe(
        'already handled',
      );
    } finally {
      tail.mockRestore();
    }
  });

  it('blocks overdue actions at the boundary and retires only the waiting cards', async () => {
    const store = storeWithTurn();
    const now = Date.now();
    const expires_at = new Date(now).toISOString();
    const done = { ...approval('done'), status: 'completed' as const };
    store.dispatch(
      setConversation([
        {
          prompt: 'mixed',
          response: 'Partial',
          error: 'refused earlier',
          tool_calls: [
            done,
            { ...approval('a'), expires_at },
            { ...question, expires_at },
          ],
        },
      ]),
    );
    await store.dispatch(approveAllToolCalls({ callId: 'a' }));
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { skipped: true } }),
    );
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    store.dispatch(expireToolPause(now));
    const turn = store.getState().conversation.queries[0];
    expect(turn.response).toBe('Partial');
    expect(turn.error).toBeUndefined();
    expect(turn.tool_calls?.[0]).toEqual(done);
    expect(turn.tool_calls?.slice(1)).toMatchObject([
      { status: 'denied', not_run: 'expired' },
      { status: 'denied', not_run: 'expired' },
    ]);
    expect(store.getState().conversation.status).toBe('idle');
  });

  it('does not expire a submitted answer while the server is processing it', () => {
    const store = storeWithTurn();
    const now = Date.now();
    const expires_at = new Date(now).toISOString();
    store.dispatch(
      setConversation([
        {
          prompt: 'q',
          tool_calls: [
            {
              ...question,
              expires_at,
              local_decision: {
                decision: 'answered',
                action: { skipped: true },
                sent: true,
              },
            },
          ],
        },
      ]),
    );
    store.dispatch(setStatus('loading'));
    store.dispatch(expireToolPause(now));
    expect(store.getState().conversation.status).toBe('loading');
    expect(
      store.getState().conversation.queries[0].tool_calls?.[0].not_run,
    ).toBeUndefined();
  });

  it('a request that settles the cards needs no reload', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      settles('a', 'b', 'c'),
    );
    const store = storeWithTurn();

    await store.dispatch(approveAllToolCalls({ callId: 'a' }));

    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(load).not.toHaveBeenCalled();
  });

  const serverRecord = (calls: ToolCallsType[]) =>
    ({
      ok: true,
      json: async () => ({
        queries: [
          { prompt: 'from the server', response: '', tool_calls: calls },
        ],
      }),
    }) as Response;
  // The connection drops before the server answers.
  const lostFrame: typeof handleSubmitToolActions = async (
    _conversationId,
    _actions,
    _token,
    _signal,
    onEvent,
  ) => {
    onEvent(
      new MessageEvent('message', {
        data: JSON.stringify({
          type: 'error',
          error: 'Connection lost.',
          code: 'connection_lost',
        }),
      }),
    );
    return undefined as never;
  };

  it('Stop before any answer reloads the chat, and cards still waiting ask again', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      (_conversationId, _actions, _token, signal) =>
        new Promise((resolve) =>
          signal.addEventListener('abort', () => resolve(undefined as never)),
        ),
    );
    load.mockResolvedValue(
      serverRecord([approval('a'), approval('b'), approval('c')]),
    );
    const store = storeWithTurn();

    const sending = store.dispatch(approveAllToolCalls({ callId: 'a' }));
    await store.dispatch(stopAnswer());
    await sending;

    expect(load.mock.calls[0]?.[0]).toBe('conv-1');
    expect(store.getState().conversation.queries[0].prompt).toBe(
      'from the server',
    );
    expect(decisionOf(store, 'a')).toBeUndefined();
    expect(decisionOf(store, 'c')).toBeUndefined();
  });

  it('a dropped connection is not taken for a refusal: the server record decides', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
    load.mockResolvedValue(
      serverRecord(
        ['a', 'b', 'c'].map((id) => ({
          ...approval(id),
          status: 'completed',
        })),
      ),
    );
    const store = storeWithTurn();

    await store.dispatch(approveAllToolCalls({ callId: 'a' }));

    expect(load.mock.calls[0]?.[0]).toBe('conv-1');
    const calls = store.getState().conversation.queries[0].tool_calls;
    expect(calls?.map((call) => call.status)).toEqual([
      'completed',
      'completed',
      'completed',
    ]);
  });

  it('a reload that lands after the user started a new chat is dropped', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
    let answer: (response: Response) => void = () => {};
    load.mockReturnValue(
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
    );
    const store = storeWithTurn();

    const sending = store.dispatch(approveAllToolCalls({ callId: 'a' }));
    for (let i = 0; i < 4; i += 1) await new Promise((r) => setTimeout(r, 0));
    expect(load).toHaveBeenCalledTimes(1);
    store.dispatch(resetConversation());
    answer(serverRecord([approval('a'), approval('b'), approval('c')]));
    await sending;

    const state = store.getState().conversation;
    expect(state.conversationId).toBeNull();
    expect(state.queries).toEqual([]);
  });

  describe("Approve, don't ask again", () => {
    let addPattern: ReturnType<typeof vi.spyOn>;
    beforeEach(() => {
      addPattern = vi
        .spyOn(devicesService, 'addAutoApprovePattern')
        .mockResolvedValue({ pattern: 'ls *' });
    });
    afterEach(() => addPattern.mockRestore());
    const deviceCall = (call_id: string) => ({
      ...approval(call_id),
      tool_name: 'remote_device',
      device_id: 'dev-1',
      arguments: { command: `ls ${call_id}` },
    });
    const storeWithDeviceTurn = (messageId?: string) => {
      const store = storeWithTurn();
      store.dispatch(
        setConversation([
          {
            prompt: 'list',
            messageId,
            tool_calls: [deviceCall('d1'), deviceCall('d2')],
          },
        ]),
      );
      return store;
    };

    it('an undone one registers nothing', async () => {
      const store = storeWithDeviceTurn();

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      store.dispatch(setToolDecision({ callId: 'd1', decision: null }));
      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'denied' }),
      );
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'approved' }),
      );

      expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
      expect(addPattern).not.toHaveBeenCalled();
    });

    it('registers the command once, when the server confirms it ran', async () => {
      vi.mocked(handleSubmitToolActions).mockImplementation(
        settles('d1', 'd2'),
      );
      const store = storeWithDeviceTurn();

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      expect(addPattern).not.toHaveBeenCalled();
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'denied' }),
      );

      expect(addPattern).toHaveBeenCalledTimes(1);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d1']);
    });

    const approveBoth = async (store: ReturnType<typeof storeWithTurn>) => {
      for (const callId of ['d1', 'd2']) {
        await store.dispatch(
          decideToolCall({ callId, decision: 'approved', sticky: true }),
        );
      }
    };
    const registered = () =>
      vi
        .mocked(devicesService.addAutoApprovePattern)
        .mock.calls.map(([, command]) => command);

    // Opening a chat from the sidebar leaves the decision's stream running.
    const otherChat = [{ prompt: 'another chat', response: 'its answer' }];
    const opensAnotherChat =
      (
        store: ReturnType<typeof storeWithTurn>,
        events: object[],
      ): typeof handleSubmitToolActions =>
      async (...args) => {
        store.dispatch(setConversation(otherChat));
        store.dispatch(setConversationId('conv-2'));
        store.dispatch(setStatus('idle'));
        return frames(events)(...args);
      };

    describe('when polling takes over', () => {
      const lostResume = [
        { type: 'message_id', message_id: 'm-1' },
        { type: 'tool_call', data: { call_id: 'd1', status: 'completed' } },
        { type: 'tool_call', data: { call_id: 'd2', status: 'pending' } },
        { type: 'error', code: 'connection_lost', message_id: 'm-1' },
      ];
      const snapshot = (second: object, status = 'complete') => ({
        message_id: 'm-1',
        status,
        tool_calls: [
          { ...deviceCall('d1'), status: 'completed' },
          { ...deviceCall('d2'), ...second },
        ],
      });
      const poll = (second: object, status?: string) =>
        ({ ok: true, json: async () => snapshot(second, status) }) as Response;

      let tail: ReturnType<typeof vi.spyOn>;
      beforeEach(() => {
        vi.mocked(handleSubmitToolActions).mockImplementation(
          frames(lostResume),
        );
        tail = vi.spyOn(conversationService, 'tailMessage');
      });
      afterEach(() => {
        vi.useRealTimers();
        tail.mockRestore();
      });

      it('registers a pending command once across the stream and repeated snapshots', async () => {
        vi.useFakeTimers();
        tail
          .mockResolvedValueOnce(poll({ status: 'success' }, 'streaming'))
          .mockResolvedValueOnce(poll({ status: 'completed' }));
        await approveBoth(storeWithDeviceTurn('m-1'));
        expect(registered()).toEqual(['ls d1', 'ls d2']);
        await vi.advanceTimersByTimeAsync(2000);
        expect(tail).toHaveBeenCalledTimes(2);
        expect(registered()).toEqual(['ls d1', 'ls d2']);
        expect(load).not.toHaveBeenCalled();
      });

      it.each([
        { status: 'denied', not_run: 'expired' },
        { status: 'completed', error_type: 'tool_not_allowed' },
      ])(
        'consumes a refusal even if a later snapshot reuses its id ($status)',
        async (refusal) => {
          vi.useFakeTimers();
          tail
            .mockResolvedValueOnce(poll(refusal, 'streaming'))
            .mockResolvedValueOnce(poll({ status: 'completed' }));
          await approveBoth(storeWithDeviceTurn('m-1'));
          await vi.advanceTimersByTimeAsync(2000);
          expect(tail).toHaveBeenCalledTimes(2);
          expect(registered()).toEqual(['ls d1']);
        },
      );

      it('carries only outstanding commands from a reload into its poll', async () => {
        const store = storeWithDeviceTurn('m-1');
        vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
        load.mockResolvedValue({
          ok: true,
          json: async () => ({
            queries: [snapshot({ status: 'pending' }, 'streaming')],
          }),
        });
        const result = Promise.withResolvers<Response>();
        tail.mockReturnValueOnce(result.promise);
        await approveBoth(store);
        expect(registered()).toEqual(['ls d1']);
        result.resolve(poll({ status: 'completed' }));
        await vi.waitFor(() =>
          expect(store.getState().conversation.status).toBe('idle'),
        );
        expect(registered()).toEqual(['ls d1', 'ls d2']);
      });

      it('keeps following the approved command without touching another open chat', async () => {
        const store = storeWithDeviceTurn('m-1');
        vi.mocked(handleSubmitToolActions).mockImplementation(
          opensAnotherChat(store, lostResume),
        );
        tail.mockResolvedValueOnce(poll({ status: 'completed' }, 'failed'));
        await approveBoth(store);
        expect(registered()).toEqual(['ls d1', 'ls d2']);
        expect(store.getState().conversation).toMatchObject({
          queries: otherChat,
          status: 'idle',
        });
        expect(load).not.toHaveBeenCalled();
      });

      it('keeps a newer answer loading when the previous command finishes polling', async () => {
        const store = storeWithDeviceTurn('m-1');
        const result = Promise.withResolvers<Response>();
        tail.mockReturnValueOnce(result.promise);
        await approveBoth(store);
        store.dispatch(addQuery({ prompt: 'next', messageId: 'm-2' }));
        store.dispatch(setStatus('loading'));
        result.resolve(poll({ status: 'completed' }));
        await vi.waitFor(() =>
          expect(registered()).toEqual(['ls d1', 'ls d2']),
        );
        expect(store.getState().conversation.status).toBe('loading');
      });

      it('keeps a confirmed command when a different chat loads before the recovery read returns', async () => {
        const store = storeWithDeviceTurn('m-1');
        vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
        const result = Promise.withResolvers<Response>();
        load.mockReturnValueOnce(result.promise).mockResolvedValueOnce({
          ok: true,
          json: async () => ({ queries: otherChat }),
        });
        const sending = approveBoth(store);
        await vi.waitFor(() => expect(load).toHaveBeenCalledTimes(1));
        await store.dispatch(loadConversation({ id: 'conv-2' }));
        result.resolve({
          ok: true,
          json: async () => ({ queries: [snapshot({ status: 'denied' })] }),
        } as Response);
        await sending;
        expect(registered()).toEqual(['ls d1']);
        expect(store.getState().conversation.conversationId).toBe('conv-2');
      });

      it('ignores a completion in another message with the same call id', async () => {
        vi.mocked(handleSubmitToolActions).mockImplementation(
          frames([
            ...lostResume.slice(0, -1),
            { ...lostResume.at(-1), message_id: 'other' },
          ]),
        );
        tail.mockResolvedValueOnce({
          ok: true,
          json: async () => ({
            ...snapshot({ status: 'completed' }),
            message_id: 'other',
          }),
        });
        await approveBoth(storeWithDeviceTurn('m-1'));
        expect(registered()).toEqual(['ls d1']);
      });

      it('ignores late frames and a competing completion after an abort', async () => {
        const store = storeWithDeviceTurn('m-1');
        vi.mocked(handleSubmitToolActions).mockImplementation(
          async (...args) => {
            handleAbort();
            store.dispatch(setStatus('idle'));
            return frames(lostResume)(...args);
          },
        );
        load.mockResolvedValue({
          ok: true,
          json: async () => ({ queries: [snapshot({ status: 'completed' })] }),
        });
        await approveBoth(store);
        expect(tail).not.toHaveBeenCalled();
        expect(registered()).toEqual([]);
      });
    });

    it('registers only completed commands even after switching chats', async () => {
      const store = storeWithDeviceTurn();
      const completed = {
        type: 'tool_call',
        data: { call_id: 'd2', status: 'completed' },
      };
      vi.mocked(handleSubmitToolActions).mockImplementation(
        opensAnotherChat(store, [
          { type: 'message_id', message_id: 'm-1' },
          { type: 'tool_call', data: { call_id: 'd1', status: 'pending' } },
          {
            type: 'tool_call',
            data: {
              call_id: 'd1',
              status: 'error',
              error_type: 'tool_not_allowed',
            },
          },
          completed,
          completed,
        ]),
      );

      await approveBoth(store);
      expect(addPattern).toHaveBeenCalledTimes(1);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d2']);
      expect(store.getState().conversation.queries).toEqual(otherChat);
    });

    it('registers the command when another chat is opened before the first frame', async () => {
      const store = storeWithDeviceTurn();
      vi.mocked(handleSubmitToolActions).mockImplementation(
        opensAnotherChat(store, [
          { type: 'message_id', message_id: 'm-1' },
          { type: 'tool_call', data: { call_id: 'd1', status: 'completed' } },
          { type: 'answer', answer: 'listed' },
          { type: 'end' },
        ]),
      );

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'denied' }),
      );

      expect(addPattern).toHaveBeenCalledTimes(1);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d1']);
      const state = store.getState().conversation;
      expect(state.conversationId).toBe('conv-2');
      expect(state.queries).toEqual(otherChat);
      expect(load).not.toHaveBeenCalled();
    });

    it('registers nothing when the pause was over and another chat is open', async () => {
      const store = storeWithDeviceTurn();
      vi.mocked(handleSubmitToolActions).mockImplementation(
        opensAnotherChat(store, [
          { type: 'error', code: 'tool_call_not_pending' },
        ]),
      );

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'denied' }),
      );

      expect(addPattern).not.toHaveBeenCalled();
      expect(load).not.toHaveBeenCalled();
      expect(store.getState().conversation.queries).toEqual(otherChat);
    });

    it.each([
      { status: 'denied', not_run: 'expired' },
      { status: 'error', error_type: 'tool_not_allowed' },
      { status: 'pending' },
    ])(
      'after a dropped send, skips commands with status $status',
      async (unconfirmed) => {
        vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
        load.mockResolvedValue({
          ok: true,
          json: async () => ({
            queries: [
              {
                prompt: 'list',
                response: '',
                tool_calls: [
                  { ...deviceCall('d1'), ...unconfirmed },
                  { ...deviceCall('d2'), status: 'completed' },
                ],
              },
            ],
          }),
        } as Response);
        const store = storeWithDeviceTurn();

        await store.dispatch(
          decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
        );
        await store.dispatch(
          decideToolCall({ callId: 'd2', decision: 'approved', sticky: true }),
        );

        expect(load).toHaveBeenCalledTimes(1);
        expect(addPattern).toHaveBeenCalledTimes(1);
        expect(addPattern.mock.calls[0].slice(0, 2)).toEqual([
          'dev-1',
          'ls d2',
        ]);
      },
    );

    it('after a partial stream, registers each confirmed command once', async () => {
      const store = storeWithDeviceTurn();
      vi.mocked(handleSubmitToolActions).mockImplementation(async (...args) => {
        await settles('d1')(...args);
        return lostFrame(...args);
      });
      load.mockResolvedValue(
        serverRecord([
          { ...deviceCall('d1'), status: 'completed' },
          { ...deviceCall('d2'), status: 'completed' },
        ]),
      );
      await approveBoth(store);
      expect(addPattern).toHaveBeenCalledTimes(2);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d1']);
      expect(addPattern.mock.calls[1].slice(0, 2)).toEqual(['dev-1', 'ls d2']);
    });

    it('after a dropped send, a call missing from its turn is not taken for one of the same id in another', async () => {
      vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
      load.mockResolvedValue({
        ok: true,
        json: async () => ({
          queries: [
            {
              prompt: 'earlier',
              response: '',
              message_id: 'm-earlier',
              tool_calls: [{ ...deviceCall('d1'), status: 'completed' }],
            },
            {
              prompt: 'list',
              response: '',
              message_id: 'm-sent',
              tool_calls: [{ ...deviceCall('d2'), status: 'completed' }],
            },
          ],
        }),
      } as Response);
      const store = storeWithTurn();
      store.dispatch(
        setConversation([
          {
            prompt: 'earlier',
            messageId: 'm-earlier',
            tool_calls: [{ ...deviceCall('d1'), status: 'completed' }],
          },
          {
            prompt: 'list',
            messageId: 'm-sent',
            tool_calls: [deviceCall('d1'), deviceCall('d2')],
          },
        ]),
      );

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'approved', sticky: true }),
      );

      expect(load).toHaveBeenCalledTimes(1);
      expect(addPattern).toHaveBeenCalledTimes(1);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d2']);
    });

    it('after a dropped send, registers a call that ran even when another still waits', async () => {
      vi.mocked(handleSubmitToolActions).mockImplementation(lostFrame);
      load.mockResolvedValue({
        ok: true,
        json: async () => ({
          queries: [
            {
              prompt: 'list',
              response: '',
              tool_calls: [
                { ...deviceCall('d1'), status: 'completed' },
                deviceCall('d2'),
              ],
            },
          ],
        }),
      } as Response);
      const store = storeWithDeviceTurn();

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      await store.dispatch(
        decideToolCall({ callId: 'd2', decision: 'approved', sticky: true }),
      );

      expect(addPattern).toHaveBeenCalledTimes(1);
      expect(addPattern.mock.calls[0].slice(0, 2)).toEqual(['dev-1', 'ls d1']);
      expect(decisionOf(store, 'd2')).toBeUndefined();
    });

    it('a refused send registers nothing', async () => {
      vi.mocked(handleSubmitToolActions).mockImplementation(
        async (_conversationId, _actions, _token, _signal, onEvent) => {
          onEvent(
            new MessageEvent('message', {
              data: JSON.stringify({ type: 'error', error: 'busy' }),
            }),
          );
          return undefined as never;
        },
      );
      const store = storeWithDeviceTurn();

      await store.dispatch(
        decideToolCall({ callId: 'd1', decision: 'approved', sticky: true }),
      );
      await store.dispatch(approveAllToolCalls({ callId: 'd2' }));

      expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
      expect(addPattern).not.toHaveBeenCalled();
    });
  });

  it('a request that failed and a chat that cannot be read leave the cards to decide again', async () => {
    vi.mocked(handleSubmitToolActions).mockRejectedValue(new Error('down'));
    const store = storeWithTurn();

    await store.dispatch(approveAllToolCalls({ callId: 'a' }));

    expect(load).toHaveBeenCalledTimes(1);
    expect(decisionOf(store, 'a')).toBeUndefined();
    expect(decisionOf(store, 'b')).toBeUndefined();
  });

  it('holds a decision until every waiting call has one, then sends them together', async () => {
    const store = storeWithTurn();

    await store.dispatch(decideToolCall({ callId: 'a', decision: 'approved' }));
    await store.dispatch(
      decideToolCall({ callId: 'b', decision: 'denied', comment: 'no' }),
    );
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    expect(decisionOf(store, 'a')).toEqual({ decision: 'approved' });

    await store.dispatch(decideToolCall({ callId: 'c', decision: 'approved' }));
    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'approved' },
      { call_id: 'b', decision: 'denied', comment: 'no' },
      { call_id: 'c', decision: 'approved' },
    ]);
  });

  it('approve all approves the undecided calls and keeps decisions already made', async () => {
    const store = storeWithTurn();

    await store.dispatch(decideToolCall({ callId: 'b', decision: 'denied' }));
    await store.dispatch(approveAllToolCalls({ callId: 'b' }));

    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'approved' },
      { call_id: 'b', decision: 'denied' },
      { call_id: 'c', decision: 'approved' },
    ]);
  });

  it('an undone decision is asked again before the turn resumes', async () => {
    const store = storeWithTurn();

    await store.dispatch(decideToolCall({ callId: 'a', decision: 'approved' }));
    store.dispatch(setToolDecision({ callId: 'a', decision: null }));
    await store.dispatch(decideToolCall({ callId: 'b', decision: 'approved' }));
    await store.dispatch(decideToolCall({ callId: 'c', decision: 'approved' }));

    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    expect(decisionOf(store, 'a')).toBeUndefined();
  });

  it('a single waiting call is sent at once', async () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([{ prompt: 'one', tool_calls: [approval('solo')] }]),
    );
    store.dispatch(setConversationId('conv-1'));

    await store.dispatch(
      decideToolCall({ callId: 'solo', decision: 'approved' }),
    );
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'solo', decision: 'approved' },
    ]);
  });

  const question = {
    ...approval('ask'),
    tool_name: 'ask_user',
    action_name: 'ask_user',
    status: 'awaiting_answer' as const,
    questions: [{ text: 'Which quarter?' }],
  };
  const mixedStore = () => {
    const store = storeWithTurn();
    store.dispatch(
      setConversation([
        {
          prompt: 'mixed',
          tool_calls: [
            approval('a'),
            question,
            approval('b'),
            {
              ...approval('connect'),
              connection_required: {
                connector_key: 'calendar',
                connector_name: 'Calendar',
                status: 'missing',
              },
            },
          ],
        },
      ]),
    );
    return store;
  };

  it('binds a submitted decision to the saved round even when a later tool reuses the call ID', async () => {
    const store = storeWithTurn();
    const expires_at = '2099-01-01T00:00:00.654321Z';
    store.dispatch(
      setConversation([
        { prompt: 'round', tool_calls: [{ ...approval('a'), expires_at }] },
      ]),
    );
    vi.mocked(handleSubmitToolActions).mockImplementation(settles('a'));
    await store.dispatch(decideToolCall({ callId: 'a', decision: 'approved' }));
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'approved', expires_at },
    ]);
  });

  it('Approve all waits for both Connect and questions, then sends each action exactly once', async () => {
    const store = mixedStore();
    vi.mocked(handleSubmitToolActions).mockImplementation(
      settles('a', 'b', 'connect'),
    );
    await store.dispatch(approveAllToolCalls({ callId: 'b' }));
    expect(decisionOf(store, 'ask')).toBeUndefined();
    expect(decisionOf(store, 'connect')).toBeUndefined();
    await store.dispatch(
      decideToolCall({ callId: 'connect', decision: 'denied' }),
    );
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { answer: 'Q3' } }),
    );
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { answer: 'Q4' } }),
    );
    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'approved' },
      { call_id: 'ask', answer: 'Q3' },
      { call_id: 'b', decision: 'approved' },
      { call_id: 'connect', decision: 'denied' },
    ]);
    expect(
      store.getState().conversation.queries[0].tool_calls![1],
    ).toMatchObject({ status: 'success', result: 'Q3' });
  });

  it('holds a skipped question for Undo and keeps an explicit denial when approving the rest', async () => {
    const store = mixedStore();
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { skipped: true } }),
    );
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    expect(
      pendingQuestionCall(store.getState().conversation.queries),
    ).toBeNull();
    store.dispatch(setToolDecision({ callId: 'ask', decision: null }));
    expect(
      pendingQuestionCall(store.getState().conversation.queries)?.call_id,
    ).toBe('ask');
    await store.dispatch(
      decideToolCall({
        callId: 'a',
        decision: 'denied',
        comment: 'wrong account',
      }),
    );
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { skipped: true } }),
    );
    await store.dispatch(
      decideToolCall({ callId: 'connect', decision: 'approved' }),
    );
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
    await store.dispatch(approveAllToolCalls({ callId: 'b' }));
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'denied', comment: 'wrong account' },
      { call_id: 'ask', skipped: true },
      { call_id: 'b', decision: 'approved' },
      { call_id: 'connect', decision: 'approved' },
    ]);
  });

  it('restores all the cards after a refused mixed submission', async () => {
    const store = mixedStore();
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_id, _actions, _token, _signal, onEvent) => {
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ type: 'error', error: 'busy' }),
          }),
        );
        return undefined as never;
      },
    );
    await store.dispatch(
      resumeQuestion({ callId: 'ask', action: { answer: 'Q3' } }),
    );
    await store.dispatch(approveAllToolCalls({ callId: 'b' }));
    await store.dispatch(
      decideToolCall({ callId: 'connect', decision: 'denied' }),
    );
    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(pendingQuestionCall(store.getState().conversation.queries)).toEqual(
      question,
    );
    expect(decisionOf(store, 'b')).toBeUndefined();
  });

  it('approve all leaves a Connect card to the user and waits for it', async () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([
        {
          prompt: 'two tools',
          tool_calls: [
            approval('a'),
            {
              ...approval('connect'),
              connection_required: {
                connector_key: 'mcp:notion',
                connector_name: 'Notion',
                status: 'missing',
              },
            },
            approval('b'),
          ],
        },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));
    const decision = (callId: string) =>
      store
        .getState()
        .conversation.queries[0].tool_calls?.find((c) => c.call_id === callId)
        ?.local_decision;

    await store.dispatch(approveAllToolCalls({ callId: 'a' }));
    expect(decision('a')).toEqual({ decision: 'approved' });
    expect(decision('connect')).toBeUndefined();
    expect(handleSubmitToolActions).not.toHaveBeenCalled();

    await store.dispatch(
      decideToolCall({ callId: 'connect', decision: 'denied' }),
    );
    expect(vi.mocked(handleSubmitToolActions).mock.calls[0][1]).toEqual([
      { call_id: 'a', decision: 'approved' },
      { call_id: 'connect', decision: 'denied' },
      { call_id: 'b', decision: 'approved' },
    ]);
  });

  it('decides the call in the latest turn when an earlier turn reused its id', async () => {
    const store = configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });
    store.dispatch(
      setConversation([
        {
          prompt: 'earlier',
          tool_calls: [{ ...approval('a'), status: 'completed' as const }],
        },
        { prompt: 'now', tool_calls: [approval('a'), approval('b')] },
      ]),
    );
    store.dispatch(setConversationId('conv-1'));

    await store.dispatch(decideToolCall({ callId: 'a', decision: 'approved' }));
    const [earlier, latest] = store.getState().conversation.queries;
    expect(earlier.tool_calls?.[0].local_decision).toBeUndefined();
    expect(latest.tool_calls?.[0].local_decision).toEqual({
      decision: 'approved',
    });
    expect(handleSubmitToolActions).not.toHaveBeenCalled();
  });

  it('clears the held decisions when the request is turned away, so the user can decide again', async () => {
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_conversationId, _actions, _token, _signal, onEvent) => {
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ type: 'error', error: 'busy' }),
          }),
        );
        return undefined as never;
      },
    );
    const store = storeWithTurn();
    store.dispatch(
      raiseError({ conversationId: 'conv-1', index: 0, message: 'earlier' }),
    );

    await store.dispatch(approveAllToolCalls({ callId: 'a' }));

    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);
    expect(decisionOf(store, 'a')).toBeUndefined();
    expect(decisionOf(store, 'c')).toBeUndefined();
    // This try's error replaced the earlier one; the cards wait again.
    expect(store.getState().conversation.queries[0].error).toBe('busy');
  });

  it('a sent decision cannot be undone or sent again while the request is open', async () => {
    let finish: () => void = () => {};
    vi.mocked(handleSubmitToolActions).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = () => resolve(undefined as never);
        }),
    );
    const store = storeWithTurn();

    const sending = store.dispatch(approveAllToolCalls({ callId: 'a' }));
    expect(decisionOf(store, 'a')).toEqual({
      decision: 'approved',
      sent: true,
    });
    await store.dispatch(decideToolCall({ callId: 'a', decision: 'denied' }));
    expect(decisionOf(store, 'a')).toEqual({
      decision: 'approved',
      sent: true,
    });
    expect(handleSubmitToolActions).toHaveBeenCalledTimes(1);

    finish();
    await sending;
  });

  it('a refusal arriving after the user opened another chat leaves that chat alone', async () => {
    let refuse: () => void = () => {};
    vi.mocked(handleSubmitToolActions).mockImplementation(
      async (_conversationId, _actions, _token, _signal, onEvent) => {
        await new Promise<void>((resolve) => {
          refuse = resolve;
        });
        onEvent(
          new MessageEvent('message', {
            data: JSON.stringify({ type: 'error', error: 'busy' }),
          }),
        );
        return undefined as never;
      },
    );
    const store = storeWithTurn();
    const sending = store.dispatch(approveAllToolCalls({ callId: 'a' }));

    // Another chat, whose waiting turn reuses a call id and holds a decision.
    store.dispatch(
      setConversation([
        { prompt: 'other', tool_calls: [approval('a'), approval('z')] },
      ]),
    );
    store.dispatch(setConversationId('conv-2'));
    store.dispatch(
      setToolDecision({ callId: 'a', decision: { decision: 'denied' } }),
    );

    refuse();
    await sending;
    expect(decisionOf(store, 'a')).toEqual({ decision: 'denied' });
  });
});

describe('the open chat name', () => {
  const makeStore = () =>
    configureStore({
      reducer: {
        conversation: reducer,
        upload: uploadReducer,
        preference: preferenceReducer,
      },
    });

  const serve = (name: string | null) =>
    vi.spyOn(conversationService, 'getConversation').mockResolvedValue({
      ok: true,
      json: async () => ({ queries: [{ prompt: 'hi' }], name }),
    } as Response);

  const name = (store: ReturnType<typeof makeStore>) =>
    store.getState().conversation.conversationName;

  // A chat opened from a link or search is not in the sidebar's loaded page.
  it('keeps the name the load returns', async () => {
    serve('Quarterly freight review');
    const store = makeStore();

    await store.dispatch(loadConversation({ id: 'c9', force: true }));

    expect(name(store)).toBe('Quarterly freight review');
  });

  it('drops the name when the chat closes or another opens', async () => {
    serve('Quarterly freight review');
    const store = makeStore();
    await store.dispatch(loadConversation({ id: 'c9', force: true }));

    store.dispatch(updateConversationId({ query: { conversationId: null } }));
    expect(name(store)).toBeNull();

    await store.dispatch(loadConversation({ id: 'c9', force: true }));
    store.dispatch(setConversationId('c10'));
    expect(name(store)).toBeNull();

    await store.dispatch(loadConversation({ id: 'c9', force: true }));
    store.dispatch(resetConversation());
    expect(name(store)).toBeNull();
  });

  it('follows a rename of the open chat only', async () => {
    serve('Quarterly freight review');
    const store = makeStore();
    await store.dispatch(loadConversation({ id: 'c9', force: true }));

    store.dispatch(renameConversation({ id: 'other', name: 'Elsewhere' }));
    expect(name(store)).toBe('Quarterly freight review');

    store.dispatch(renameConversation({ id: 'c9', name: 'Q4 freight' }));
    expect(name(store)).toBe('Q4 freight');
  });
});
