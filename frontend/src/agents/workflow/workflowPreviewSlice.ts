import { createAsyncThunk, createSlice, PayloadAction } from '@reduxjs/toolkit';

import conversationService from '../../api/services/conversationService';
import { Query, Status } from '../../conversation/conversationModels';
import { readChatRequest } from '../../personRequests/chatRequest';
import {
  Attachment,
  clearAttachments,
  toSendableAttachments,
} from '../../upload/uploadSlice';
import { RetryConfig, WorkflowEdge, WorkflowNode } from '../types/workflow';

export interface WorkflowExecutionStep {
  nodeId: string;
  nodeType: string;
  nodeTitle: string;
  /** `waiting`: an Ask a Person step the run stopped at. */
  status: 'pending' | 'running' | 'completed' | 'failed' | 'waiting';
  reasoning?: string;
  startedAt?: number;
  completedAt?: number;
  stateDelta?: Record<string, unknown>;
  output?: unknown;
  error?: string;
  /** A loop's items so far: how many there are, ended and failed. */
  items?: LoopItemProgress;
  /** The step's place in the run's saved steps, to fetch its full values. */
  stepIndex?: number;
  /** The stream sent a summary: the event would have been too large. */
  summarized?: boolean;
  /** The start of an output too large to stream whole. */
  outputPreview?: string;
  outputTruncated?: boolean;
  /** The node streams its status only (``stream_output: none``). */
  outputOmitted?: boolean;
  /** Keys a summarized step set, without their values. */
  stateKeysChanged?: string[];
  /** While a retry runs: its attempt (from 2), out of how many. */
  attempt?: number;
  maxAttempts?: number;
  /** Why the previous attempt failed. */
  retryError?: string;
  /** How many attempts a step that ran more than once took. */
  attempts?: number;
}

export interface LoopItemProgress {
  total: number;
  done: number;
  failed: number;
}

interface WorkflowData {
  name: string;
  description?: string;
  retry_defaults?: RetryConfig | null;
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
}

export interface WorkflowQuery extends Query {
  executionSteps?: WorkflowExecutionStep[];
  // The run id for this query's execution; lets the artifacts panel list the
  // run's produced artifacts (GET /api/artifacts?workflow_run_id=).
  workflowRunId?: string;
  /** False for an unsaved draft's run: nothing is stored under its id. */
  workflowRunSaved?: boolean;
}

export interface WorkflowPreviewState {
  queries: WorkflowQuery[];
  status: Status;
  executionSteps: WorkflowExecutionStep[];
  activeNodeId: string | null;
  // True while the Preview drawer is mounted; lets global overlays (the
  // upload toast) shift off the drawer's right-side input.
  previewOpen: boolean;
}

const initialState: WorkflowPreviewState = {
  queries: [],
  status: 'idle',
  executionSteps: [],
  activeNodeId: null,
  previewOpen: false,
};

let abortController: AbortController | null = null;

export function handleWorkflowPreviewAbort() {
  if (abortController) {
    abortController.abort();
    abortController = null;
  }
}

interface ThunkState {
  preference: {
    token: string | null;
  };
  workflowPreview: WorkflowPreviewState;
  upload: { attachments: Attachment[] };
}

/** Server-assigned ids of completed attachments, for the run's ``attachments``. */
export function collectCompletedAttachmentIds(
  attachments: Attachment[],
): string[] {
  return toSendableAttachments(attachments).map((att) => att.id);
}

/** Locale key of the message shown when a Preview send is blocked. */
export const UNSAVED_DRAFT_ATTACHMENTS_MESSAGE =
  'agents.workflow.preview.unsavedDraftAttachments';

/**
 * Reason a Preview send must be blocked, or null when it may proceed. An
 * unsaved draft has no persisted ``workflow_id``, so the backend can't bridge
 * uploaded documents into the run — it would execute with the docs silently
 * dropped. Block instead, keeping the uploads for a retry after the save.
 */
export function previewSendBlockReason(
  workflowId: string | null | undefined,
  hasCompletedAttachment: boolean,
): string | null {
  if (!workflowId && hasCompletedAttachment) {
    return UNSAVED_DRAFT_ATTACHMENTS_MESSAGE;
  }
  return null;
}

/**
 * Completed attachment ids eligible for a run. Attachments only survive as
 * run-scoped artifacts when the run persists a ``workflow_runs`` row, which
 * needs a saved ``workflow_id``; on an unsaved draft none are eligible (the UI
 * blocks that send upstream), so they are neither sent nor cleared.
 */
export function collectRunAttachmentIds(
  attachments: Attachment[],
  workflowId: string | null | undefined,
): string[] {
  if (!workflowId) return [];
  return collectCompletedAttachmentIds(attachments);
}

export const fetchWorkflowPreviewAnswer = createAsyncThunk<
  void,
  {
    question: string;
    workflowData: WorkflowData;
    indx?: number;
    workflowId?: string | null;
  },
  { state: ThunkState }
>(
  'workflowPreview/fetchAnswer',
  async (
    { question, workflowData, indx, workflowId },
    { dispatch, getState },
  ) => {
    if (abortController) abortController.abort();
    abortController = new AbortController();
    const { signal } = abortController;

    const state = getState();

    if (state.preference) {
      // Doc-driven workflows read uploaded files as run-scoped artifacts; pass
      // the completed attachment ids so the backend bridges them (user-scoped).
      // Gated on a saved workflow_id: an unsaved draft can't bridge them, so we
      // neither send nor clear the uploads (the Preview UI blocks that send and
      // keeps them for a retry after saving).
      const attachmentIds = collectRunAttachmentIds(
        state.upload.attachments,
        workflowId,
      );
      if (attachmentIds.length > 0) dispatch(clearAttachments());

      // A saved workflow id lets the run persist a ``workflow_runs`` row so its
      // produced artifacts are listable + authz'd; omitted for unsaved drafts.
      const payload = {
        question,
        workflow: workflowData,
        ...(workflowId ? { workflow_id: workflowId } : {}),
        ...(attachmentIds.length > 0 ? { attachments: attachmentIds } : {}),
        save_conversation: false,
        visibility: 'hidden',
      };

      await new Promise<void>((resolve, reject) => {
        conversationService
          .answerStream(payload, state.preference.token, signal)
          .then((response) => {
            if (!response.body) throw Error('No response body');

            let buffer = '';
            const reader = response.body.getReader();
            const decoder = new TextDecoder('utf-8');

            const processStream = ({
              done,
              value,
            }: ReadableStreamReadResult<Uint8Array>): Promise<void> | void => {
              if (done) {
                resolve();
                return;
              }

              buffer += decoder.decode(value, { stream: true });
              const lines = buffer.split('\n');
              buffer = lines.pop() || '';

              const currentState = getState();

              for (const line of lines) {
                if (line.startsWith('data:')) {
                  try {
                    const data = JSON.parse(line.slice(5));
                    const targetIndex =
                      indx ?? currentState.workflowPreview.queries.length - 1;

                    if (data.type === 'end') {
                      dispatch(workflowPreviewSlice.actions.setStatus('idle'));
                    } else if (data.type === 'workflow_run') {
                      dispatch(
                        setWorkflowRunId({
                          index: targetIndex,
                          workflowRunId: data.workflow_run_id,
                          saved: data.run_saved,
                        }),
                      );
                    } else if (data.type === 'thought') {
                      dispatch(
                        updateThought({
                          index: targetIndex,
                          query: { thought: data.thought },
                        }),
                      );
                    } else if (data.type === 'workflow_loop_item') {
                      if (data.status !== 'running') {
                        dispatch(
                          updateLoopItem({
                            index: targetIndex,
                            nodeId: data.node_id,
                            total: data.item_count,
                            failed: data.status === 'failed',
                          }),
                        );
                      }
                    } else if (
                      data.type === 'workflow_step' &&
                      // A loop item's steps show as the loop's item count.
                      !data.parent_node_id
                    ) {
                      dispatch(
                        updateExecutionStep({
                          index: targetIndex,
                          step: {
                            nodeId: data.node_id,
                            nodeType: data.node_type,
                            nodeTitle: data.node_title,
                            status: data.status,
                            reasoning: data.reasoning,
                            // Older streams (pre-rename) still say state_snapshot.
                            stateDelta: data.state_delta ?? data.state_snapshot,
                            output: data.output,
                            error: data.error,
                            stepIndex: data.step_index,
                            summarized: data.summarized,
                            outputPreview: data.output_preview,
                            outputTruncated: data.output_truncated,
                            outputOmitted: data.output_omitted,
                            stateKeysChanged: data.state_keys_changed,
                            attempt: data.attempt,
                            maxAttempts: data.max_attempts,
                            retryError: data.retry_error,
                            attempts: data.attempts,
                          },
                        }),
                      );
                      if (data.status === 'running') {
                        dispatch(setActiveNodeId(data.node_id));
                      }
                    } else if (data.type === 'person_request') {
                      // The run stopped to ask a person; nothing picks the
                      // rest up here, so the preview only says it waits.
                      dispatch(
                        setPersonRequest({
                          index: targetIndex,
                          request: data.request,
                        }),
                      );
                    } else if (data.type === 'source') {
                      dispatch(
                        updateStreamingSource({
                          index: targetIndex,
                          query: { sources: data.source ?? [] },
                        }),
                      );
                    } else if (data.type === 'tool_call') {
                      dispatch(
                        updateToolCall({
                          index: targetIndex,
                          tool_call: data.data,
                        }),
                      );
                    } else if (data.type === 'error') {
                      dispatch(
                        workflowPreviewSlice.actions.setStatus('failed'),
                      );
                      dispatch(
                        workflowPreviewSlice.actions.raiseError({
                          index: targetIndex,
                          message: data.error,
                          code: data.code,
                          params: data.params,
                        }),
                      );
                    } else if (data.type === 'structured_answer') {
                      dispatch(
                        updateStreamingQuery({
                          index: targetIndex,
                          query: {
                            response: data.answer,
                            structured: data.structured,
                            schema: data.schema,
                          },
                        }),
                      );
                    } else if (data.answer !== undefined) {
                      dispatch(
                        updateStreamingQuery({
                          index: targetIndex,
                          query: { response: data.answer },
                        }),
                      );
                    }
                  } catch {
                    /* empty */
                  }
                }
              }

              return reader.read().then(processStream);
            };

            reader.read().then(processStream).catch(reject);
          })
          .catch(reject);
      });
    }
  },
);

export const workflowPreviewSlice = createSlice({
  name: 'workflowPreview',
  initialState,
  reducers: {
    addQuery(state, action: PayloadAction<Query>) {
      state.queries.push(action.payload);
    },
    resendQuery(
      state,
      action: PayloadAction<{ index: number; prompt: string; query?: Query }>,
    ) {
      state.queries = [
        ...state.queries.slice(0, action.payload.index),
        { prompt: action.payload.prompt },
      ];
      state.executionSteps = [];
      state.activeNodeId = null;
    },
    updateStreamingQuery(
      state,
      action: PayloadAction<{
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { index, query } = action.payload;
      if (state.status === 'idle') return;

      if (query.response !== undefined) {
        state.queries[index].response =
          (state.queries[index].response || '') + query.response;
      }

      if (query.structured !== undefined) {
        state.queries[index].structured = query.structured;
      }

      if (query.schema !== undefined) {
        state.queries[index].schema = query.schema;
      }
    },
    updateThought(
      state,
      action: PayloadAction<{
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { index, query } = action.payload;
      if (query.thought !== undefined) {
        state.queries[index].thought =
          (state.queries[index].thought || '') + query.thought;
      }
    },
    updateStreamingSource(
      state,
      action: PayloadAction<{
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { index, query } = action.payload;
      if (!state.queries[index].sources) {
        state.queries[index].sources = query?.sources;
      } else if (query.sources) {
        state.queries[index].sources!.push(...query.sources);
      }
    },
    updateToolCall(state, action) {
      const { index, tool_call } = action.payload;

      if (!state.queries[index].tool_calls) {
        state.queries[index].tool_calls = [];
      }

      const existingIndex = state.queries[index].tool_calls.findIndex(
        (call: { call_id: string }) => call.call_id === tool_call.call_id,
      );

      if (existingIndex !== -1) {
        const existingCall = state.queries[index].tool_calls[existingIndex];
        state.queries[index].tool_calls[existingIndex] = {
          ...existingCall,
          ...tool_call,
        };
      } else {
        state.queries[index].tool_calls.push(tool_call);
      }
    },
    updateExecutionStep(
      state,
      action: PayloadAction<{
        index: number;
        step: Partial<WorkflowExecutionStep> & {
          nodeId: string;
          nodeType: string;
          nodeTitle: string;
          status: WorkflowExecutionStep['status'];
        };
      }>,
    ) {
      const { index, step } = action.payload;

      if (!state.queries[index]) return;
      if (!state.queries[index].executionSteps) {
        state.queries[index].executionSteps = [];
      }

      const querySteps = state.queries[index].executionSteps!;
      const existingIndex = querySteps.findIndex(
        (s) => s.nodeId === step.nodeId,
      );

      const updatedStep: WorkflowExecutionStep = {
        nodeId: step.nodeId,
        nodeType: step.nodeType,
        nodeTitle: step.nodeTitle,
        status: step.status,
        reasoning: step.reasoning,
        stateDelta: step.stateDelta,
        output: step.output,
        error: step.error,
        stepIndex: step.stepIndex,
        summarized: step.summarized,
        outputPreview: step.outputPreview,
        outputTruncated: step.outputTruncated,
        outputOmitted: step.outputOmitted,
        stateKeysChanged: step.stateKeysChanged,
        startedAt:
          existingIndex !== -1
            ? querySteps[existingIndex].startedAt
            : Date.now(),
        completedAt:
          step.status === 'completed' || step.status === 'failed'
            ? Date.now()
            : existingIndex !== -1
              ? querySteps[existingIndex].completedAt
              : undefined,
      };

      // A running event past the first attempt is a retry of the same step;
      // the end event says how many attempts it took.
      if (step.status === 'running' && (step.attempt ?? 1) > 1) {
        updatedStep.attempt = step.attempt;
        if (step.maxAttempts) updatedStep.maxAttempts = step.maxAttempts;
        if (step.retryError) updatedStep.retryError = step.retryError;
      } else if (step.status !== 'running' && (step.attempts ?? 1) > 1) {
        updatedStep.attempts = step.attempts;
      }

      if (existingIndex !== -1) {
        updatedStep.stateDelta =
          step.stateDelta ?? querySteps[existingIndex].stateDelta;
        updatedStep.output = step.output ?? querySteps[existingIndex].output;
        updatedStep.error = step.error ?? querySteps[existingIndex].error;
        updatedStep.items = querySteps[existingIndex].items;
        querySteps[existingIndex] = updatedStep;
      } else {
        querySteps.push(updatedStep);
      }

      const globalIndex = state.executionSteps.findIndex(
        (s) => s.nodeId === step.nodeId,
      );
      if (globalIndex !== -1) {
        state.executionSteps[globalIndex] = updatedStep;
      } else {
        state.executionSteps.push(updatedStep);
      }
    },
    updateLoopItem(
      state,
      action: PayloadAction<{
        index: number;
        nodeId: string;
        total: number;
        failed: boolean;
      }>,
    ) {
      const { index, nodeId, total, failed } = action.payload;
      const bump = (step: WorkflowExecutionStep | undefined) => {
        if (!step) return;
        const items = step.items ?? { total, done: 0, failed: 0 };
        step.items = {
          total,
          done: items.done + 1,
          failed: items.failed + (failed ? 1 : 0),
        };
      };
      bump(
        state.queries[index]?.executionSteps?.find((s) => s.nodeId === nodeId),
      );
      bump(state.executionSteps.find((s) => s.nodeId === nodeId));
    },
    setWorkflowRunId(
      state,
      action: PayloadAction<{
        index: number;
        workflowRunId: string;
        saved?: boolean;
      }>,
    ) {
      const { index, workflowRunId, saved } = action.payload;
      if (state.queries[index]) {
        state.queries[index].workflowRunId = workflowRunId;
        state.queries[index].workflowRunSaved = saved;
      }
    },
    setActiveNodeId(state, action: PayloadAction<string | null>) {
      state.activeNodeId = action.payload;
    },
    setStatus(state, action: PayloadAction<Status>) {
      state.status = action.payload;
    },
    raiseError(
      state,
      action: PayloadAction<{
        index: number;
        message: string;
        code?: string;
        params?: Query['errorParams'];
      }>,
    ) {
      const { index, message, code, params } = action.payload;
      const query = state.queries[index];
      query.error = message;
      query.errorCode = code;
      query.errorParams = params;
    },
    resetWorkflowPreview: (state) => {
      state.queries = initialState.queries;
      state.status = initialState.status;
      state.executionSteps = initialState.executionSteps;
      state.activeNodeId = initialState.activeNodeId;
      handleWorkflowPreviewAbort();
    },
    setPersonRequest(
      state,
      action: PayloadAction<{ index: number; request: unknown }>,
    ) {
      const query = state.queries[action.payload.index];
      const view = readChatRequest(action.payload.request);
      if (query && view) query.personRequest = view;
    },
    // A retry reruns a query in place: its earlier run's steps (and a
    // loop's item counts) start over, and the request it stopped at goes.
    clearQueryRun(state, action: PayloadAction<{ index: number }>) {
      const query = state.queries[action.payload.index];
      if (query) {
        query.executionSteps = [];
        delete query.personRequest;
        delete query.error;
        delete query.errorCode;
        delete query.errorParams;
      }
      state.executionSteps = [];
      state.activeNodeId = null;
    },
    setPreviewOpen: (state, action: PayloadAction<boolean>) => {
      state.previewOpen = action.payload;
    },
  },
  extraReducers(builder) {
    builder
      .addCase(fetchWorkflowPreviewAnswer.pending, (state) => {
        state.status = 'loading';
        state.executionSteps = [];
        state.activeNodeId = null;
      })
      .addCase(fetchWorkflowPreviewAnswer.rejected, (state, action) => {
        if (action.meta.aborted) {
          state.status = 'idle';
          return;
        }
        state.status = 'failed';
        if (state.queries.length > 0) {
          state.queries[state.queries.length - 1].error =
            'Something went wrong';
        }
      });
  },
});

interface RootStateWithWorkflowPreview {
  workflowPreview: WorkflowPreviewState;
}

export const selectWorkflowPreviewQueries = (
  state: RootStateWithWorkflowPreview,
) => state.workflowPreview.queries;
export const selectWorkflowPreviewStatus = (
  state: RootStateWithWorkflowPreview,
) => state.workflowPreview.status;
export const selectWorkflowExecutionSteps = (
  state: RootStateWithWorkflowPreview,
) => state.workflowPreview.executionSteps;
export const selectActiveNodeId = (state: RootStateWithWorkflowPreview) =>
  state.workflowPreview.activeNodeId;
export const selectWorkflowPreviewOpen = (
  state: RootStateWithWorkflowPreview,
) => state.workflowPreview.previewOpen;

export const {
  addQuery,
  resendQuery,
  updateStreamingQuery,
  updateThought,
  updateStreamingSource,
  updateToolCall,
  updateExecutionStep,
  updateLoopItem,
  setWorkflowRunId,
  setActiveNodeId,
  setStatus,
  raiseError,
  resetWorkflowPreview,
  clearQueryRun,
  setPersonRequest,
  setPreviewOpen,
} = workflowPreviewSlice.actions;

export default workflowPreviewSlice.reducer;
