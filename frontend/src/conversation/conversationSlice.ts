import { envVar } from '@/env';
import i18next from 'i18next';
import {
  AsyncThunkPayloadCreator,
  createAsyncThunk,
  createListenerMiddleware,
  createSlice,
  PayloadAction,
} from '@reduxjs/toolkit';

import type { Agent } from '../agents/types';
import activityService from '../api/services/activityService';
import { ApiError } from '../api/services/apiError';
import conversationService from '../api/services/conversationService';
import devicesService from '../api/services/devicesService';
import {
  sseEventReceived,
  type SSEEvent,
} from '../notifications/notificationsSlice';
import { isPageAttended } from '../backgroundJobs/usePageVisible';
import { shownConversationId } from '../backgroundJobs/usePresence';
import { getConversations } from '../preferences/preferenceApi';
import {
  receiveConversations,
  renameConversation,
  selectChatModelId,
  setSelectedAgent,
  setSelectedModel,
} from '../preferences/preferenceSlice';
import type { RootState } from '../store';
import {
  addAttachment,
  clearAttachments,
  selectSendableAttachmentIds,
} from '../upload/uploadSlice';
import { wakeFromMetadata } from '../backgroundJobs/kinds';
import { readChatRequest } from '../personRequests/chatRequest';
import { newIdempotencyKey } from '../utils/idempotency';
import {
  captureWorkspace,
  PERSONAL_WORKSPACE,
  requestWorkspace,
} from '../workspace/requestWorkspace';
import type { ItemWorkspace } from '../workspace/useFollowItemWorkspace';
import { switchWorkspace } from '../workspace/workspaceSlice';
import {
  appendAnswerText,
  appendThoughtText,
  hydrateSegments,
  recordToolCall,
} from './answerSegments';
import {
  CONNECTION_LOST,
  type ErrorParams,
  readStreamError,
  setErrorDetail,
  type StreamError,
} from './curatedError';
import {
  handleFetchAnswer,
  handleFetchAnswerSteaming,
  handleSubmitToolActions,
  handleV1ChatCompletionStreaming,
  type ToolAction,
} from './conversationHandlers';
import {
  Answer,
  ConversationState,
  FEEDBACK,
  MessageStatus,
  Query,
  ResearchStep,
  Status,
  TERMINATED_RESPONSE_PLACEHOLDER,
} from './conversationModels';
import {
  answeredCall,
  findQuestionCall,
  type QuestionAction,
} from './questionCall';
import {
  canApproveAll,
  needsDecision,
  pauseForToolActions,
  expireToolPause as expirePause,
  pauseExpired,
} from './toolPause';
import { lastShownIndex } from './shownQueries';
import { ToolCallsType } from './types';
import { readJobArtifacts } from './artifactChips';
import {
  applyLoopItem,
  applyWorkflowStep,
  WorkflowLoopItemEvent,
  WorkflowStepEvent,
} from './workflowProgress';

// The API stores feedback lowercase ('like' / 'dislike') so analytics can
// count it; the thumbs compare against the uppercase FEEDBACK union.
function toClientFeedback(value: unknown): FEEDBACK | undefined {
  if (typeof value !== 'string') return undefined;
  const upper = value.toUpperCase();
  return upper === 'LIKE' || upper === 'DISLIKE' ? upper : undefined;
}

const FAILED_FALLBACK = 'Generation failed before completing.';

/**
 * A failed turn's stored error as ``{message, code, params}``. The backend
 * stores curated text in ``error``, its reason in ``error_code``
 * (``context_length_exceeded``) and the values it was worded from in
 * ``error_params``; an ``error`` object with ``message``, ``code`` and
 * ``params`` is read too. Older rows carry only the text.
 */
export function readStoredError(
  error: unknown,
  code: unknown,
  params?: unknown,
): { message: string; code?: string; params?: ErrorParams } {
  if (error && typeof error === 'object') {
    const obj = error as {
      message?: unknown;
      code?: unknown;
      params?: unknown;
    };
    return readStoredError(obj.message, obj.code ?? code, obj.params ?? params);
  }
  const stored = readStreamError({ error, code, params });
  return { ...stored, message: stored.message || FAILED_FALLBACK };
}

// Timeouts and workflows can save the work completed before an error.
// A terminated producer may instead have left its reservation placeholder.
function keepsFailedAnswer(
  code: string | undefined,
  workflowRunId: string | undefined,
  response: unknown,
): boolean {
  if (response === TERMINATED_RESPONSE_PLACEHOLDER) return false;
  return (
    code === 'time_limit' ||
    (Boolean(workflowRunId) && typeof response === 'string' && response !== '')
  );
}

export function mapServerQueryToClient(raw: any): Query {
  const status = raw?.status as MessageStatus | undefined;
  const isTerminalComplete = status === 'complete';
  const isFailed = status === 'failed';
  const metadata = raw?.metadata || {};

  // Empty arrays are JS-truthy; coercing to undefined keeps the
  // renderer from rendering a blank bubble for in-flight rows and
  // matches the shape live-stream queries start with.
  const toolCalls = Array.isArray(raw?.tool_calls) ? raw.tool_calls : undefined;
  const sources = Array.isArray(raw?.sources) ? raw.sources : undefined;
  const query: Query = {
    prompt: raw?.prompt ?? '',
    feedback: toClientFeedback(raw?.feedback),
    thought: raw?.thought ?? undefined,
    sources: sources && sources.length > 0 ? sources : undefined,
    tool_calls: toolCalls && toolCalls.length > 0 ? toolCalls : undefined,
    workflow_run_id: raw?.workflow_run_id ?? undefined,
    attachments: raw?.attachments ?? undefined,
    messageId: raw?.message_id ?? undefined,
    timestamp: raw?.timestamp ?? undefined,
    messageStatus: status,
    requestId: raw?.request_id ?? undefined,
    lastHeartbeatAt: raw?.last_heartbeat_at ?? undefined,
  };

  if (raw?.compression_summary) query.compressionSummary = true;
  const wake = wakeFromMetadata(metadata);
  if (wake) query.wake = wake;
  // The request the turn stopped at (an Ask a Person step): its card.
  const personRequest = readChatRequest(metadata.person_request);
  if (personRequest) query.personRequest = personRequest;
  const jobArtifacts = readJobArtifacts(metadata.job_artifacts);
  if (jobArtifacts) query.job_artifacts = jobArtifacts;

  if (isFailed) {
    const stored = readStoredError(
      metadata.error,
      metadata.error_code,
      metadata.error_params,
    );
    query.error = stored.message;
    setErrorDetail(query, stored.code, stored.params);
  }
  if (
    isTerminalComplete ||
    (isFailed &&
      keepsFailedAnswer(query.errorCode, query.workflow_run_id, raw?.response))
  ) {
    query.response = raw?.response ?? '';
    // The order the parts streamed in, saved with the message.
    query.segments = hydrateSegments(
      raw?.segments ?? metadata.segments,
      query.response,
      query.thought,
    );
  }
  return query;
}

// Placeholder still being produced server-side; client should tail
// rather than treat as idle.
export function isInFlightMessage(query: Query | undefined): boolean {
  if (!query) return false;
  return (
    query.messageStatus === 'pending' || query.messageStatus === 'streaming'
  );
}

const initialState: ConversationState = {
  queries: [],
  status: 'idle',
  conversationId: null,
  conversationName: null,
};

const API_STREAMING = envVar('VITE_API_STREAMING') === 'true';
const USE_V1_API = envVar('VITE_USE_V1_API') === 'true';

let loadSeq = 0;
let abortController: AbortController | null = null;

// The agent key each conversation /v1 started in this session was created
// for. A later question in that chat names it, so its turns (and the results
// its tools store) stay in the conversation the tool step downloads from; an
// id /v1 did not create for this key would be refused as not found.
const v1ConversationKeys = new Map<string, string>();

export function handleAbort() {
  if (abortController) {
    abortController.abort();
    abortController = null;
  }
}

/**
 * A thunk that streams into the chat. It gets the stream's signal; once it
 * settles there is no stream left for Stop to close.
 */
function streamed<Arg, Result, Api>(
  body: (arg: Arg, api: Api, signal: AbortSignal) => Promise<Result>,
): (arg: Arg, api: Api) => Promise<Result> {
  return async (arg, api) => {
    // A reload can outlive Stop. Discard its snapshot before it replaces
    // the new answer and resets the chat to idle.
    ++loadSeq;
    if (abortController) abortController.abort();
    const controller = new AbortController();
    abortController = controller;
    try {
      return await body(arg, api, controller.signal);
    } finally {
      if (abortController === controller) abortController = null;
    }
  };
}

/** How long the chat's Stop waits for the server to take it before closing. */
export const STOP_REQUEST_TIMEOUT_MS = 1000;

/** Whether a Stop is out: another press while it is would send it again. */
let stopping = false;

/**
 * The chat's Stop. Tells the server first, so the answer is saved as stopped
 * rather than as a dropped connection, then closes the stream. An answer
 * stopped before it wrote anything says so at once, as it will after a
 * reload.
 */
export const stopAnswer = createAsyncThunk<void, void>(
  'conversation/stopAnswer',
  async (_arg, { dispatch, getState }) => {
    stopping = true;
    try {
      await stop(dispatch, getState);
    } finally {
      stopping = false;
    }
  },
  { condition: () => !stopping },
);

async function stop(
  dispatch: (action: unknown) => unknown,
  getState: () => unknown,
): Promise<void> {
  const controller = abortController;
  const { conversation, preference } = getState() as RootState;
  const conversationId = conversation.conversationId;
  const index = conversation.queries.length - 1;
  const messageId = conversation.queries[index]?.messageId;
  let taken = false;
  // Not only a stream of this tab's: an answer picked back up after a
  // reload is followed by polling, and only the server can stop it.
  if (messageId && conversation.status === 'loading') {
    taken = await Promise.race([
      activityService.stopMessage(messageId, preference.token).then(
        () => true,
        () => false,
      ),
      new Promise<boolean>((resolve) =>
        setTimeout(() => resolve(false), STOP_REQUEST_TIMEOUT_MS),
      ),
    ]);
  }
  if (abortController === controller) {
    handleAbort();
    // A closed stream never gets its terminal event, which is what ends
    // loading. An answer picked back up is left to its tail, which ends it
    // once the server has saved the stop.
    if (
      controller &&
      (getState() as RootState).conversation.conversationId === conversationId
    )
      dispatch(conversationSlice.actions.setStatus('idle'));
  }
  // The user may have opened another chat while the request was out: mark
  // only the answer that was stopped, in the chat it belongs to.
  const after = (getState() as RootState).conversation;
  if (!taken || after.conversationId !== conversationId) return;
  const at = after.queries.findIndex((query) => query.messageId === messageId);
  const query = after.queries[at];
  if (query && !query.response && !query.error) {
    dispatch(
      conversationSlice.actions.raiseError({
        conversationId,
        index: at,
        message: 'Stopped before any response was produced.',
        code: 'stopped',
      }),
    );
  }
}

// Loads a conversation and applies it to the slice. Returns
// ``{data, stale}``: ``stale`` true means a newer load or stream has superseded
// this one (or Redux already matches), so callers should not react to
// the returned data; ``data`` null with ``stale`` false means 404.
export type LoadConversationResult = {
  data: any | null;
  stale: boolean;
};

// The fields of a loaded chat that say which agent it belongs to.
export type ConversationAgentFields = {
  agent_id?: string | null;
  is_shared_usage?: boolean;
  shared_token?: string | null;
};

export type LoadConversationArgs = {
  id: string;
  force?: boolean;
  // The chat's agent (null for none), awaited before anything is applied
  // so its messages and agent card change in one render. Without it the
  // selected agent is left alone.
  resolveAgent?: (data: ConversationAgentFields) => Promise<Agent | null>;
  // A refresh nobody asked for (an event): dropped when this tab starts
  // streaming an answer before it lands, which it would otherwise overwrite.
  unlessStreaming?: boolean;
  // A reload of the open chat: dropped when another chat (or a new one) is
  // open by the time it lands, which it would otherwise replace.
  whileOpen?: boolean;
  // Show a notice on the last visible turn when the reload applies.
  notice?: string;
  // A dropped approval may be settled by this read or its message tail.
  autoApprove?: {
    messageId?: string;
    index: number;
    commands: PendingCommands;
  };
};

/** The workspace a loaded chat lives in, or null when it doesn't say. */
function chatWorkspaceId(data: {
  workspace?: ItemWorkspace | null;
}): string | null {
  const item = data.workspace;
  if (!item) return null;
  return item.kind === 'personal' ? PERSONAL_WORKSPACE : (item.team_id ?? null);
}

export const loadConversation = createAsyncThunk<
  LoadConversationResult,
  LoadConversationArgs
>('loadConversation', async (args, { dispatch, getState, signal }) => {
  const { id, force, resolveAgent, unlessStreaming, whileOpen, autoApprove } =
    args;
  const seq = ++loadSeq;
  const workspace = captureWorkspace();
  const state = getState() as RootState;
  const token = state.preference.token;
  if (!force && state.conversation.conversationId === id) {
    return { data: null, stale: true };
  }
  const response = await conversationService.getConversation(id, token);
  // A switch while the chat was out (or a newer load) leaves this one
  // behind: following the chat into its workspace would undo the switch,
  // and a refusal must not send the new workspace's page to a new chat.
  // A recovery read can still confirm the original message's commands
  // after another chat opened. Its contents must never replace that chat.
  if ((seq !== loadSeq && !autoApprove?.messageId) || !workspace.isCurrent()) {
    return { data: null, stale: true };
  }
  if (!response.ok) {
    return { data: null, stale: seq !== loadSeq };
  }
  const data = await response.json();
  let approvedIndex = -1;
  const current = getState() as RootState;
  if (
    autoApprove &&
    !signal.aborted &&
    workspace.isCurrent() &&
    current.preference.token === token &&
    current.conversation.conversationId &&
    Array.isArray(data?.queries)
  ) {
    approvedIndex = autoApprove.messageId
      ? data.queries.findIndex(
          (query: { message_id?: string }) =>
            query.message_id === autoApprove.messageId,
        )
      : autoApprove.index;
    settleCommands(
      autoApprove.commands,
      data.queries[approvedIndex]?.tool_calls,
      token,
    );
  }
  if (seq !== loadSeq || !workspace.isCurrent()) {
    return { data: null, stale: true };
  }
  if (!data) return { data: null, stale: false };
  let agent: Agent | null | undefined;
  try {
    agent = resolveAgent ? await resolveAgent(data) : undefined;
  } catch (error) {
    // A superseded load must not reject: its caller would navigate away
    // from the newer chat.
    if (seq !== loadSeq) return { data: null, stale: true };
    throw error;
  }

  // A later load or stream wins. Tell the caller not to navigate away.
  if (seq !== loadSeq) {
    return { data: null, stale: true };
  }
  // A switch while the agent resolved (a switch to another workspace's new
  // chat issues no load) must not bring this chat into that workspace. The
  // one switch that stands is the resolver's follow into the chat's own.
  if (!workspace.isCurrent() && requestWorkspace() !== chatWorkspaceId(data)) {
    return { data: null, stale: true };
  }
  if (
    unlessStreaming &&
    (getState() as RootState).conversation.status === 'loading'
  ) {
    return { data: null, stale: true };
  }
  if (whileOpen && (getState() as RootState).conversation.conversationId !== id)
    return { data: null, stale: true };

  const mappedQueries = (data.queries || []).map(mapServerQueryToClient);
  if (args.notice && mappedQueries.length)
    mappedQueries[lastShownIndex(mappedQueries)].notice = args.notice;
  if (agent !== undefined) dispatch(setSelectedAgent(agent));
  dispatch(conversationSlice.actions.setConversation(mappedQueries));
  dispatch(
    conversationSlice.actions.updateConversationId({
      query: { conversationId: id },
    }),
  );
  dispatch(
    conversationSlice.actions.setConversationName(
      typeof data.name === 'string' ? data.name : null,
    ),
  );

  // Only tail the trailing message; earlier in-flight rows are rare.
  const lastIdx = mappedQueries.length - 1;
  const lastQuery = mappedQueries[lastIdx];
  if (lastQuery && lastQuery.messageId && isInFlightMessage(lastQuery)) {
    dispatch(
      tailInFlightMessage({
        messageId: lastQuery.messageId,
        index: lastIdx,
        conversationId: id,
        commands: lastIdx === approvedIndex ? autoApprove?.commands : undefined,
      }),
    );
  }
  return { data, stale: false };
});

/** Keep a rejected send visible when the server's chat replaces its local row. */
export function reloadAfterRejectedSkip(id: string, question: string) {
  return loadConversation({
    id,
    force: true,
    whileOpen: true,
    unlessStreaming: true,
    notice: i18next.t('conversation.toolApproval.skipChanged', {
      question,
      interpolation: { escapeValue: false },
    }),
  });
}

type FetchAnswerArgs = {
  question: string;
  indx?: number;
  attachmentIds?: string[];
  skipPauseExpiresAt?: string;
};

export const fetchAnswer = createAsyncThunk<Answer, FetchAnswerArgs>(
  'fetchAnswer',
  streamed(answerQuestion),
);

async function answerQuestion(
  arg: FetchAnswerArgs,
  {
    dispatch,
    getState,
  }: Parameters<AsyncThunkPayloadCreator<Answer, FetchAnswerArgs>>[1],
  signal: AbortSignal,
): Promise<Answer> {
  const { question, indx } = arg;

  let isSourceUpdated = false;
  const state = getState() as RootState;
  // Explicit ids (new sends and retries pass the ids bound to the turn)
  // keep the wire payload in sync with what the query row displays.
  // The fallback reads the composer state for callers that predate the
  // argument and consumes it, which loses the ids on a later retry.
  let attachmentIds: string[];
  if (arg.attachmentIds !== undefined) {
    attachmentIds = arg.attachmentIds;
  } else {
    attachmentIds = selectSendableAttachmentIds(state);
    if (attachmentIds.length > 0) {
      dispatch(clearAttachments());
    }
  }

  // Mutable so the SSE handler can adopt a server-assigned id and
  // keep passing it to reducer guards once the early ``message_id``
  // event lands.
  let currentConversationId = state.conversation.conversationId;
  const modelId =
    state.preference.selectedAgent?.default_model_id ||
    selectChatModelId(state);

  // Reuse the key on the target Query when present (retry path),
  // else mint and persist so a later retry can re-send it.
  const targetIndexForKey =
    indx ?? Math.max(state.conversation.queries.length - 1, 0);
  let idempotencyKey =
    state.conversation.queries[targetIndexForKey]?.idempotencyKey;
  if (!idempotencyKey) {
    idempotencyKey = newIdempotencyKey();
    dispatch(
      conversationSlice.actions.updateQuery({
        index: targetIndexForKey,
        query: { idempotencyKey },
      }),
    );
  }

  // HTTP and streamed refusals belong to the same turn. A late response
  // must not displace a newer choice or a different chat's answer.
  const failTurn = (error: StreamError) => {
    const current = getState() as RootState;
    const { conversation } = current;
    if (
      signal.aborted ||
      conversation.conversationId !== currentConversationId ||
      conversation.queries[targetIndexForKey]?.idempotencyKey !== idempotencyKey
    )
      return;
    dispatch(conversationSlice.actions.setStatus('failed'));
    dispatch(
      conversationSlice.actions.raiseError({
        conversationId: currentConversationId,
        index: targetIndexForKey,
        ...error,
      }),
    );
    if (
      error.code === 'model_unavailable' &&
      !state.preference.selectedAgent &&
      selectChatModelId(current) === modelId
    )
      dispatch(setSelectedModel(null));
  };

  let rejectedSkip: string | undefined;
  if (state.preference) {
    const agentKey = state.preference.selectedAgent?.key;
    if (USE_V1_API && agentKey) {
      // Build history from prior queries for v1 format
      const v1History = state.conversation.queries
        .filter((q) => q.response && !q.compressionSummary)
        .map((q) => ({ prompt: q.prompt, response: q.response || '' }));

      await handleV1ChatCompletionStreaming(
        question,
        signal,
        agentKey,
        v1History,
        (event) => {
          const data = JSON.parse(event.data);
          const targetIndex = indx ?? state.conversation.queries.length - 1;

          // Live Redux check; the closure ``state`` is a stale snapshot.
          if (
            currentConversationId ===
            (getState() as RootState).conversation.conversationId
          ) {
            if (data.type === 'end') {
              dispatch(conversationSlice.actions.setStatus('idle'));
              // Through the shared refresh, so a generated title announced while
              // it runs gets a list read after it (see refreshConversationList).
              void refreshConversationList(getState, dispatch);
              if (!isSourceUpdated) {
                dispatch(
                  updateStreamingSource({
                    conversationId: currentConversationId,
                    index: targetIndex,
                    query: { sources: [] },
                  }),
                );
              }
            } else if (data.type === 'id') {
              // /v1 sends no ``message_id``, so a new chat learns its id
              // here. Adopt it in the closure too, or the live guard above
              // drops every later event (tool_calls refs, end); and leave
              // status alone, as the ``message_id`` branch does.
              const currentState = getState() as RootState;
              if (currentState.conversation.conversationId === null) {
                dispatch(conversationSlice.actions.setConversationId(data.id));
                currentConversationId = data.id;
                v1ConversationKeys.set(data.id, agentKey);
              }
            } else if (data.type === 'message_id') {
              if (data.conversation_id) {
                const currentState = getState() as RootState;
                if (currentState.conversation.conversationId === null) {
                  // setConversationId leaves status='loading'; the
                  // status-touching updateConversationId would flip it
                  // to 'idle' and drop subsequent chunks.
                  dispatch(
                    conversationSlice.actions.setConversationId(
                      data.conversation_id,
                    ),
                  );
                  currentConversationId = data.conversation_id;
                }
              }
              dispatch(
                conversationSlice.actions.updateMessageMeta({
                  index: targetIndex,
                  messageId: data.message_id,
                  requestId: data.request_id,
                  timestamp: data.timestamp,
                }),
              );
            } else if (data.type === 'thought') {
              dispatch(
                updateThought({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { thought: data.thought },
                }),
              );
            } else if (data.type === 'source') {
              isSourceUpdated = true;
              dispatch(
                updateStreamingSource({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { sources: data.source ?? [] },
                }),
              );
            } else if (data.type === 'tool_call') {
              dispatch(
                updateToolCall({
                  index: targetIndex,
                  tool_call: data.data as ToolCallsType,
                }),
              );
            } else if (data.type === 'tool_calls') {
              dispatch(
                conversationSlice.actions.setToolResultRefs({
                  index: targetIndex,
                  toolCalls: data.tool_calls,
                }),
              );
            } else if (data.type === 'tool_calls_pending') {
              dispatch(
                conversationSlice.actions.pauseForToolActions({
                  index: targetIndex,
                  pending: data.data?.pending_tool_calls,
                }),
              );
            } else if (data.type === 'person_request') {
              dispatch(
                conversationSlice.actions.setPersonRequest({
                  index: targetIndex,
                  request: data.request,
                }),
              );
            } else if (data.type === 'notice') {
              dispatch(
                conversationSlice.actions.raiseNotice({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  message: data.notice ?? '',
                }),
              );
            } else if (data.type === 'guardrail') {
              if (data.retract) {
                dispatch(
                  conversationSlice.actions.retractResponse({
                    conversationId: currentConversationId,
                    index: targetIndex,
                  }),
                );
              }
            } else if (data.type === 'error') {
              dispatch(conversationSlice.actions.setStatus('failed'));
              dispatch(
                conversationSlice.actions.raiseError({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  ...readStreamError(data),
                }),
              );
            } else {
              dispatch(
                updateStreamingQuery({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { response: data.answer },
                }),
              );
            }
          }
        },
        undefined,
        attachmentIds.length > 0 ? attachmentIds : undefined,
        currentConversationId &&
          v1ConversationKeys.get(currentConversationId) === agentKey
          ? currentConversationId
          : undefined,
      );
    } else if (API_STREAMING) {
      await handleFetchAnswerSteaming(
        question,
        signal,
        state.preference.token,
        state.preference.selectedDocs || [],
        currentConversationId,
        state.preference.prompt.id,
        (event) => {
          const data = JSON.parse(event.data);
          const targetIndex = indx ?? state.conversation.queries.length - 1;

          // Live Redux check; the closure ``state`` is a stale snapshot.
          if (
            currentConversationId ===
            (getState() as RootState).conversation.conversationId
          ) {
            if (data.type === 'end') {
              dispatch(conversationSlice.actions.setStatus('idle'));
              // Only update research status if this query has research data
              const currentState = getState() as RootState;
              if (currentState.conversation.queries[targetIndex]?.research) {
                dispatch(
                  updateResearchProgress({
                    index: targetIndex,
                    progress: { status: 'complete' },
                  }),
                );
              }
              // Through the shared refresh, so a generated title announced while
              // it runs gets a list read after it (see refreshConversationList).
              void refreshConversationList(getState, dispatch);
              if (!isSourceUpdated) {
                dispatch(
                  updateStreamingSource({
                    conversationId: currentConversationId,
                    index: targetIndex,
                    query: { sources: [] },
                  }),
                );
              }
            } else if (data.type === 'id') {
              // Only update the conversationId if it's currently null
              const currentState = getState() as RootState;
              if (currentState.conversation.conversationId === null) {
                dispatch(
                  updateConversationId({
                    query: { conversationId: data.id },
                  }),
                );
              }
            } else if (data.type === 'message_id') {
              if (data.conversation_id) {
                const currentState = getState() as RootState;
                if (currentState.conversation.conversationId === null) {
                  // setConversationId leaves status='loading'; the
                  // status-touching updateConversationId would flip it
                  // to 'idle' and drop subsequent chunks.
                  dispatch(
                    conversationSlice.actions.setConversationId(
                      data.conversation_id,
                    ),
                  );
                  currentConversationId = data.conversation_id;
                }
              }
              dispatch(
                conversationSlice.actions.updateMessageMeta({
                  index: targetIndex,
                  messageId: data.message_id,
                  requestId: data.request_id,
                  timestamp: data.timestamp,
                }),
              );
            } else if (data.type === 'thought') {
              const result = data.thought;
              dispatch(
                updateThought({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { thought: result },
                }),
              );
            } else if (data.type === 'source') {
              isSourceUpdated = true;
              dispatch(
                updateStreamingSource({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { sources: data.source ?? [] },
                }),
              );
            } else if (data.type === 'tool_call') {
              dispatch(
                updateToolCall({
                  index: targetIndex,
                  tool_call: data.data as ToolCallsType,
                }),
              );
            } else if (data.type === 'tool_calls') {
              dispatch(
                conversationSlice.actions.setToolResultRefs({
                  index: targetIndex,
                  toolCalls: data.tool_calls,
                }),
              );
            } else if (data.type === 'tool_calls_pending') {
              dispatch(
                conversationSlice.actions.pauseForToolActions({
                  index: targetIndex,
                  pending: data.data?.pending_tool_calls,
                }),
              );
            } else if (data.type === 'workflow_run') {
              dispatch(
                conversationSlice.actions.setWorkflowRunId({
                  index: targetIndex,
                  workflowRunId: data.workflow_run_id,
                  stepTotal: data.step_total,
                }),
              );
            } else if (data.type === 'workflow_step') {
              dispatch(
                conversationSlice.actions.updateWorkflowStep({
                  index: targetIndex,
                  step: data,
                  at: Date.now(),
                }),
              );
            } else if (data.type === 'workflow_loop_item') {
              dispatch(
                conversationSlice.actions.updateWorkflowLoopItem({
                  index: targetIndex,
                  item: data,
                }),
              );
            } else if (data.type === 'person_request') {
              // The run stopped at an Ask a Person step; the turn ends next
              // (`end`), and its card shows who is asked.
              dispatch(
                conversationSlice.actions.setPersonRequest({
                  index: targetIndex,
                  request: data.request,
                }),
              );
            } else if (data.type === 'research_plan') {
              dispatch(
                updateResearchPlan({
                  index: targetIndex,
                  plan: data.data.steps,
                  complexity: data.data.complexity,
                }),
              );
            } else if (data.type === 'research_progress') {
              dispatch(
                updateResearchProgress({
                  index: targetIndex,
                  progress: data.data,
                }),
              );
            } else if (data.type === 'notice') {
              dispatch(
                conversationSlice.actions.raiseNotice({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  message: data.notice ?? '',
                }),
              );
            } else if (data.type === 'guardrail') {
              if (data.retract) {
                dispatch(
                  conversationSlice.actions.retractResponse({
                    conversationId: currentConversationId,
                    index: targetIndex,
                  }),
                );
              }
            } else if (
              data.type === 'error' &&
              data.code === CONNECTION_LOST &&
              data.message_id &&
              currentConversationId
            ) {
              // Only this client lost the stream; the answer may still be
              // running on the server. Follow it by polling, which shows it
              // when it lands, rather than fail a turn the user would then
              // resend, which supersedes the one still running.
              dispatch(
                tailInFlightMessage({
                  messageId: data.message_id,
                  index: targetIndex,
                  conversationId: currentConversationId,
                }),
              );
            } else if (
              data.type === 'error' &&
              arg.skipPauseExpiresAt !== undefined &&
              data.code === NOT_PENDING_CODE
            ) {
              rejectedSkip = readStreamError(data).message;
            } else if (data.type === 'error') {
              failTurn(readStreamError(data));
            } else if (data.type === 'structured_answer') {
              dispatch(
                updateStreamingQuery({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: {
                    response: data.answer,
                    structured: data.structured,
                    schema: data.schema,
                  },
                }),
              );
            } else {
              dispatch(
                updateStreamingQuery({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  query: { response: data.answer },
                }),
              );
            }
          }
        },
        indx,
        state.preference.selectedAgent?.id,
        attachmentIds,
        true,
        modelId,
        idempotencyKey,
        (state.preference.selectedFolders ?? []).map((folder) => folder.id),
        arg.skipPauseExpiresAt,
      );
    } else {
      const answer = await handleFetchAnswer(
        question,
        signal,
        state.preference.token,
        state.preference.selectedDocs || [],
        state.conversation.conversationId,
        state.preference.prompt.id,
        state.preference.selectedAgent?.id,
        attachmentIds,
        true,
        modelId,
        idempotencyKey,
        (state.preference.selectedFolders ?? []).map((folder) => folder.id),
        arg.skipPauseExpiresAt,
      ).catch((error: unknown) => {
        if (!(error instanceof ApiError)) throw error;
        if (error.code === NOT_PENDING_CODE) rejectedSkip = error.message;
        else if (error.code === 'model_unavailable')
          failTurn({ message: error.message || error.code, code: error.code });
        else throw error;
      });
      if (answer) {
        // A title is a name, not a path: shown whole (`API / Authentication`).
        const sourcesPrepped = answer.sources;

        const targetIndex = indx ?? state.conversation.queries.length - 1;

        dispatch(
          updateQuery({
            index: targetIndex,
            query: {
              response: answer.answer,
              thought: answer.thought,
              sources: sourcesPrepped,
              tool_calls: answer.toolCalls,
            },
          }),
        );
        dispatch(
          updateConversationId({
            query: { conversationId: answer.conversationId },
          }),
        );
        // Through the shared refresh, so a generated title announced while
        // it runs gets a list read after it (see refreshConversationList).
        void refreshConversationList(getState, dispatch);
        dispatch(conversationSlice.actions.setStatus('idle'));
      }
    }
    // The server refused the skip before saving anything. Restore the
    // actual chat, including turns an optimistic edit may have removed.
    const { conversation: current, upload } = getState() as RootState;
    if (
      rejectedSkip !== undefined &&
      !signal.aborted &&
      currentConversationId &&
      current.conversationId === currentConversationId &&
      current.queries[targetIndexForKey]?.idempotencyKey === idempotencyKey
    ) {
      // The pre-send snapshot still has the cleared files and their draft
      // keys. Reattach only those sent from the composer, leaving newer
      // selections and files belonging to an edited turn alone.
      if (
        attachmentIds.length &&
        (indx === undefined || arg.attachmentIds === undefined)
      ) {
        const missing = new Set(attachmentIds);
        for (const file of upload.attachments)
          missing.delete(file.attachmentId ?? file.id);
        for (const file of state.upload.attachments) {
          const id = file.attachmentId ?? file.id;
          if (file.status !== 'completed' || !missing.has(id)) continue;
          missing.delete(id);
          dispatch(addAttachment(file));
        }
      }
      dispatch(conversationSlice.actions.setStatus('failed'));
      dispatch(
        conversationSlice.actions.raiseError({
          conversationId: currentConversationId,
          index: targetIndexForKey,
          message: rejectedSkip,
          code: NOT_PENDING_CODE,
        }),
      );
      await dispatch(reloadAfterRejectedSkip(currentConversationId, question));
    }
  }
  return {
    conversationId: null,
    title: null,
    answer: '',
    query: question,
    result: '',
    thought: '',
    sources: [],
    tool_calls: [],
  };
}

// Poll until terminal status or timeout. Leaving the chat stops polling
// unless a device command still needs confirmation.
const TAIL_POLL_INTERVAL_MS = 2000;
const TAIL_MAX_POLL_DURATION_MS = 10 * 60 * 1000;

/** The error code of a decision for an approval that is no longer waiting. */
export const NOT_PENDING_CODE = 'tool_call_not_pending';

/** Why a ``tool.approval.cleared`` means the open chat shows a stale approval. */
const APPROVAL_RETIRED_REASONS = new Set([
  'moved_on',
  'expired',
  'decided',
  'interrupted',
]);

/** Whether a turn's calls include one paused for the user to decide, answer or run. */
export function isWaitingOnUser(toolCalls: unknown): boolean {
  return (
    Array.isArray(toolCalls) &&
    toolCalls.some(
      (call) =>
        call?.status === 'awaiting_approval' ||
        call?.status === 'awaiting_answer' ||
        call?.status === 'requires_client_execution',
    )
  );
}

/** Messages whose tail found them deleted and reloaded their chat for it. */
const reloadedForGoneMessage = new Set<string>();

export const tailInFlightMessage = createAsyncThunk<
  void,
  {
    messageId: string;
    index: number;
    conversationId: string;
    commands?: PendingCommands;
  }
>(
  'tailInFlightMessage',
  async (
    { messageId, index, conversationId, commands },
    { dispatch, getState, signal },
  ) => {
    const initialState = getState() as RootState;
    const token = initialState.preference.token;
    const workspace = captureWorkspace();
    const start = Date.now();
    const canFollow = () => {
      const now = getState() as RootState;
      return (
        !signal.aborted &&
        workspace.isCurrent() &&
        now.preference.token === token &&
        !!now.conversation.conversationId
      );
    };
    const showingMessage = () => {
      const now = (getState() as RootState).conversation;
      return (
        now.conversationId === conversationId &&
        now.queries[index]?.messageId === messageId
      );
    };
    const setStatus = (status: Status) => {
      // A late poll may still settle its command after another answer starts.
      const { queries } = (getState() as RootState).conversation;
      if (showingMessage() && index === lastShownIndex(queries))
        dispatch(conversationSlice.actions.setStatus(status));
    };
    setStatus('loading');

    while (Date.now() - start < TAIL_MAX_POLL_DURATION_MS) {
      if (!canFollow()) return;
      if (!showingMessage() && !commands?.size) return;

      let resp: Response;
      try {
        resp = await conversationService.tailMessage(messageId, token);
        if (!canFollow()) return;
      } catch {
        await new Promise((r) => setTimeout(r, TAIL_POLL_INTERVAL_MS));
        continue;
      }

      // 404 → row deleted: the conversation was wiped, or a continuation
      // ended silent or failed and took its message back out. Reload the
      // chat if it is still open, so the message does not linger.
      if (resp.status === 404) {
        // A newer answer started in this chat meanwhile: it owns the status now.
        const now = (getState() as RootState).conversation;
        if (
          now.conversationId !== conversationId ||
          now.queries[now.queries.length - 1]?.messageId !== messageId
        )
          return;
        dispatch(conversationSlice.actions.setStatus('idle'));
        // Once per message: a reload that still lists it must not tail it again and again.
        if (
          !reloadedForGoneMessage.has(messageId) &&
          (getState() as RootState).conversation.conversationId ===
            conversationId
        ) {
          reloadedForGoneMessage.add(messageId);
          dispatch(
            loadConversation({
              id: conversationId,
              force: true,
              unlessStreaming: true,
            }),
          );
        }
        return;
      }

      if (!resp.ok) {
        await new Promise((r) => setTimeout(r, TAIL_POLL_INTERVAL_MS));
        continue;
      }

      const data = await resp.json();
      if (!canFollow()) return;
      if (data?.message_id && data.message_id !== messageId) return;
      // A device preference survives opening another chat. Only update the
      // visible row and its status if this is still the same message.
      if (commands?.size) settleCommands(commands, data?.tool_calls, token);
      if (showingMessage())
        dispatch(
          conversationSlice.actions.applyMessageTail({ index, tail: data }),
        );
      else if (!commands?.size) return;

      const status = data?.status as MessageStatus | undefined;
      if (status === 'complete' || status === 'failed') {
        setStatus(status === 'failed' ? 'failed' : 'idle');
        return;
      }
      // Paused for the user (an approval, a client-side tool): nothing is
      // generating, so wait as a live pause does, not with "Generating…"
      // and Stop. The decision resumes the turn in a new stream.
      if (isWaitingOnUser(data?.tool_calls)) {
        setStatus('awaiting_tool_actions');
        return;
      }
      await new Promise((r) => setTimeout(r, TAIL_POLL_INTERVAL_MS));
    }
    // Hard timeout: drop status to idle so the user can interact again.
    setStatus('idle');
  },
);

/** Commands approved with "don't ask again", keyed by call id for one submission. */
type PendingCommands = Map<string, { deviceId: string; command: string }>;

type SubmitToolActionsArgs = {
  toolActions: ToolAction[];
  // The paused turn; the latest shown turn when not given.
  index?: number;
  // Auto-approved on their device once the server confirms each command.
  autoApprove?: PendingCommands;
};

/** A claim or a pending event can still precede a dispatch-time refusal. */
function commandCompleted(call: ToolCallsType | undefined): boolean {
  return (
    (call?.status === 'completed' || call?.status === 'success') &&
    !call.not_run &&
    !call.error_type
  );
}

/** Consume the first result, including a refusal, across stream, reload and repeated polls. */
function settleCommands(
  commands: PendingCommands,
  calls: ToolCallsType[] | undefined,
  token: string | null,
): void {
  if (!Array.isArray(calls)) return;
  for (const call of calls) {
    const command = commands.get(call?.call_id);
    if (!command || call.status === 'pending') continue;
    commands.delete(call.call_id);
    if (commandCompleted(call))
      void devicesService
        .addAutoApprovePattern(command.deviceId, command.command, token)
        .catch((err) => console.error('auto-approve register failed', err));
  }
}

/**
 * How a tool-actions request went: `ran` once the server took it (the resumed
 * run may still fail later), `closed` if the pause was already over (the turn reloads),
 * `refused` when it was turned away before anything ran (an error frame
 * first: a 400, a 429), `lost` when the connection dropped before the server
 * answered, `polling` when its message tail took over, `stopped` when this side
 * closed the request (Stop, New chat) before the server answered: the same
 * doubt, and the user asked to stop, so the turn reloads rather than retries.
 */
export type ToolActionsOutcome =
  'ran' | 'closed' | 'refused' | 'lost' | 'polling' | 'stopped';

export const submitToolActions = createAsyncThunk<
  ToolActionsOutcome,
  SubmitToolActionsArgs
>('submitToolActions', streamed(sendToolActions));

/**
 * The latest turn holding ``callId`` (a provider may reuse a call id across
 * turns) and its calls still waiting on approval, a connection or an answer.
 */
function approvalTurn(
  queries: Query[],
  callId: string,
): { index: number; waiting: ToolCallsType[] } | null {
  const index = queries.findLastIndex((query) =>
    query.tool_calls?.some((call) => call.call_id === callId),
  );
  if (index === -1 || pauseExpired(queries[index].tool_calls, Date.now()))
    return null;
  return {
    index,
    waiting: (queries[index].tool_calls ?? []).filter(needsDecision),
  };
}

/**
 * Send the turn's approval decisions once every waiting call has one. The
 * server settles a paused turn in one resume and denies any call the request
 * leaves out, so deciding one card must not resume the turn on its own.
 */
const submitTurnDecisions = createAsyncThunk<void, { callId: string }>(
  'submitTurnDecisions',
  async ({ callId }, { dispatch, getState }) => {
    const { conversationId, queries } = (getState() as RootState).conversation;
    const turn = approvalTurn(queries, callId);
    if (!turn || !turn.waiting.length) return;
    // Every card decided, and not already on its way.
    if (
      turn.waiting.some(
        (call) => !call.local_decision || call.local_decision.sent,
      )
    )
      return;
    const { index } = turn;
    const toolActions = turn.waiting.map((call) => {
      const held = call.local_decision!;
      // Providers may reuse the same call ID in another round. Echo the
      // exact server timestamp without losing its sub-millisecond precision.
      const target = {
        call_id: call.call_id,
        ...(call.expires_at ? { expires_at: call.expires_at } : {}),
      };
      if (held.decision === 'answered') return { ...target, ...held.action };
      const { decision, comment } = held;
      return {
        ...target,
        decision,
        ...(comment ? { comment } : {}),
      };
    });
    // Sent: no Undo or second decision while the request is open.
    turn.waiting.forEach((call) =>
      dispatch(
        conversationSlice.actions.setToolDecision({
          callId: call.call_id,
          index,
          decision: { ...call.local_decision!, sent: true },
        }),
      ),
    );
    // A refused try's error leaves the turn: deciding again is the retry.
    if (queries[index].error)
      dispatch(
        conversationSlice.actions.updateQuery({
          index,
          query: {
            error: undefined,
            errorCode: undefined,
            errorParams: undefined,
          },
        }),
      );
    // Remember which commands the user wants to auto-approve after they run.
    const autoApprove: PendingCommands = new Map();
    for (const call of turn.waiting) {
      const command = call.arguments?.command;
      const held = call.local_decision!;
      if (
        held.decision === 'approved' &&
        held.sticky &&
        call.device_id &&
        typeof command === 'string' &&
        command
      )
        autoApprove.set(call.call_id, { deviceId: call.device_id, command });
    }
    const sent = await dispatch(
      submitToolActions({ toolActions, index, autoApprove }),
    );
    const outcome: ToolActionsOutcome | 'failed' =
      submitToolActions.fulfilled.match(sent) ? sent.payload : 'failed';
    // A competing tab's result or the message tail replaces this whole turn.
    // Do not fold a local answer into it or start a second read.
    if (outcome === 'closed' || outcome === 'polling') return;
    // Only on this turn of the chat that sent them.
    const stillOpen = () =>
      (getState() as RootState).conversation.conversationId === conversationId;
    const clearDecisions = () =>
      toolActions.forEach((action) =>
        dispatch(
          conversationSlice.actions.setToolDecision({
            callId: action.call_id,
            index,
            decision: null,
          }),
        ),
      );
    // The sent turn as the open chat now shows it: found by its message
    // after a reload (a provider may reuse a call id in another turn).
    const { messageId } = queries[index];
    const sentTurn = () => {
      if (!stillOpen()) return undefined;
      const now = (getState() as RootState).conversation.queries;
      return messageId
        ? now.find((query) => query.messageId === messageId)
        : now[index];
    };
    const callNow = (callId: string) =>
      sentTurn()?.tool_calls?.find((call) => call.call_id === callId);
    const stillWaiting = () =>
      toolActions.some(({ call_id }) => {
        const call = callNow(call_id);
        return call && needsDecision(call);
      });
    // Refusals and unanswered standalone questions can be retried. For
    // uncertain tool decisions, and anything stopped before an answer,
    // check the saved outcome first (below).
    if (
      outcome === 'refused' ||
      (outcome !== 'ran' &&
        outcome !== 'stopped' &&
        turn.waiting.every((call) => call.status === 'awaiting_answer'))
    ) {
      if (sentTurn()) clearDecisions();
      return;
    }
    if (outcome === 'ran') {
      // Questions fold while held. Keep that answer when the resumed stream
      // omits the question's result, but never overwrite a server record.
      for (const { call_id } of toolActions) {
        const call = callNow(call_id);
        const held = call?.local_decision;
        if (
          call?.status === 'awaiting_answer' &&
          held?.decision === 'answered' &&
          held.sent
        )
          dispatch(
            updateToolCall({
              index,
              tool_call: {
                ...answeredCall(call, held.action),
                local_decision: undefined,
              },
            }),
          );
      }
      if (!stillWaiting() && !autoApprove.size) return;
    }
    // The request ended without settling the cards: stopped or dropped
    // before an answer, so the server may or may not have taken it. Its
    // record says which; when it cannot be read, the cards ask again (a
    // decision the server already took is answered "not pending", which
    // reloads the chat).
    if (!stillOpen() || !conversationId) return;
    await dispatch(
      loadConversation({
        id: conversationId,
        force: true,
        unlessStreaming: true,
        whileOpen: true,
        autoApprove: autoApprove.size
          ? { messageId, index, commands: autoApprove }
          : undefined,
      }),
    );
    if (!stillOpen()) return;
    if (stillWaiting()) clearDecisions();
  },
);

/** Record one approval decision; the turn resumes when all are decided. */
export const decideToolCall = createAsyncThunk<
  void,
  {
    callId: string;
    decision: 'approved' | 'denied';
    comment?: string;
    /** Approve, don't ask again (a remote device's command). */
    sticky?: boolean;
  }
>(
  'decideToolCall',
  async ({ callId, decision, comment, sticky }, { dispatch, getState }) => {
    const turn = approvalTurn(
      (getState() as RootState).conversation.queries,
      callId,
    );
    const call = turn?.waiting.find((c) => c.call_id === callId);
    // Already sent with the turn's other decisions.
    if (
      !turn ||
      call?.status !== 'awaiting_approval' ||
      call.local_decision?.sent
    )
      return;
    dispatch(
      conversationSlice.actions.setToolDecision({
        callId,
        index: turn.index,
        decision: {
          decision,
          ...(comment ? { comment } : {}),
          ...(sticky && decision === 'approved' ? { sticky } : {}),
        },
      }),
    );
    await dispatch(submitTurnDecisions({ callId }));
  },
);

/**
 * Approve every undecided approval of the turn holding ``callId``, and resume
 * it once nothing else in the turn is left to decide.
 */
export const approveAllToolCalls = createAsyncThunk<void, { callId: string }>(
  'approveAllToolCalls',
  async ({ callId }, { dispatch, getState }) => {
    const turn = approvalTurn(
      (getState() as RootState).conversation.queries,
      callId,
    );
    if (!turn) return;
    turn.waiting.filter(canApproveAll).forEach((call) =>
      dispatch(
        conversationSlice.actions.setToolDecision({
          callId: call.call_id,
          index: turn.index,
          decision: { decision: 'approved' },
        }),
      ),
    );
    await dispatch(submitTurnDecisions({ callId }));
  },
);

/** Hold an answer or skip exactly as an approval until the turn can resume. */
export const resumeQuestion = createAsyncThunk<
  void,
  { callId: string; action: QuestionAction }
>('resumeQuestion', async ({ callId, action }, { dispatch, getState }) => {
  const { queries } = (getState() as RootState).conversation;
  const { index, call } = findQuestionCall(queries, callId);
  if (
    call?.status !== 'awaiting_answer' ||
    call.local_decision ||
    pauseExpired(queries[index].tool_calls, Date.now())
  )
    return;
  dispatch(
    conversationSlice.actions.setToolDecision({
      callId,
      index,
      decision: { decision: 'answered', action },
    }),
  );
  await dispatch(submitTurnDecisions({ callId }));
});

async function sendToolActions(
  { toolActions, index, autoApprove }: SubmitToolActionsArgs,
  {
    dispatch,
    getState,
  }: Parameters<AsyncThunkPayloadCreator<void, SubmitToolActionsArgs>>[1],
  signal: AbortSignal,
): Promise<ToolActionsOutcome> {
  const state = getState() as RootState;
  const conversationId = state.conversation.conversationId;
  // A stored compression summary after the paused turn is not the turn.
  const pausedIndex = index ?? lastShownIndex(state.conversation.queries);
  const messageId = state.conversation.queries[pausedIndex]?.messageId;
  if (!conversationId) {
    const targetIndex = pausedIndex;
    if (targetIndex >= 0) {
      dispatch(
        conversationSlice.actions.raiseError({
          conversationId: null,
          index: targetIndex,
          message:
            'Cannot submit decision — the conversation was not initialized. Please retry the question.',
        }),
      );
    }
    dispatch(conversationSlice.actions.setStatus('failed'));
    return 'refused';
  }

  dispatch(conversationSlice.actions.setStatus('loading'));

  // Fresh per submission: a tool decision is its own logical action.
  const idempotencyKey = newIdempotencyKey();
  let outcome: ToolActionsOutcome | null = null;
  await handleSubmitToolActions(
    conversationId,
    toolActions,
    state.preference.token,
    signal,
    (event) => {
      const data = JSON.parse(event.data);
      const targetIndex = pausedIndex;
      if (
        signal.aborted ||
        outcome === 'closed' ||
        outcome === 'refused' ||
        outcome === 'polling'
      )
        return;
      if (
        data.type === 'error' &&
        (data.code === NOT_PENDING_CODE || data.code === 'resume_in_progress')
      ) {
        outcome = 'closed';
        return;
      }
      // The first frame tells whether the server took the request, whichever
      // chat is open by then.
      if (outcome === null) {
        outcome =
          data.type !== 'error'
            ? 'ran'
            : data.code === CONNECTION_LOST
              ? 'lost'
              : 'refused';
      }
      // Follow this command even if the user switched chats. A lost stream
      // hands its remaining commands to the message tail, with no second read.
      if (outcome === 'ran' && data.type === 'tool_call' && autoApprove?.size)
        settleCommands(autoApprove, [data.data], state.preference.token);
      if (
        data.type === 'error' &&
        data.code === CONNECTION_LOST &&
        data.message_id &&
        (!messageId || messageId === data.message_id)
      ) {
        outcome = 'polling';
        dispatch(
          tailInFlightMessage({
            messageId: data.message_id,
            index: targetIndex,
            conversationId,
            commands: autoApprove,
          }),
        );
        return;
      }
      // The rest writes the turn: only into the chat that sent it.
      if (
        (getState() as RootState).conversation.conversationId !== conversationId
      )
        return;

      if (data.type === 'end') {
        dispatch(conversationSlice.actions.setStatus('idle'));
        // Through the shared refresh, so a generated title announced while
        // it runs gets a list read after it (see refreshConversationList).
        void refreshConversationList(getState, dispatch);
      } else if (data.type === 'id') {
        // conversation ID already set
      } else if (data.type === 'message_id') {
        // Re-stamp; continuation reuses the original placeholder.
        dispatch(
          conversationSlice.actions.updateMessageMeta({
            index: targetIndex,
            messageId: data.message_id,
            requestId: data.request_id,
            timestamp: data.timestamp,
          }),
        );
      } else if (data.type === 'thought') {
        dispatch(
          updateThought({
            conversationId,
            index: targetIndex,
            query: { thought: data.thought },
          }),
        );
      } else if (data.type === 'source') {
        dispatch(
          updateStreamingSource({
            conversationId,
            index: targetIndex,
            query: { sources: data.source ?? [] },
          }),
        );
      } else if (data.type === 'tool_call') {
        dispatch(
          updateToolCall({
            index: targetIndex,
            tool_call: data.data as ToolCallsType,
          }),
        );
      } else if (data.type === 'tool_calls') {
        dispatch(
          conversationSlice.actions.setToolResultRefs({
            index: targetIndex,
            toolCalls: data.tool_calls,
          }),
        );
      } else if (data.type === 'tool_calls_pending') {
        dispatch(
          conversationSlice.actions.pauseForToolActions({
            index: targetIndex,
            pending: data.data?.pending_tool_calls,
          }),
        );
      } else if (data.type === 'notice') {
        dispatch(
          conversationSlice.actions.raiseNotice({
            conversationId,
            index: targetIndex,
            message: data.notice ?? '',
          }),
        );
      } else if (data.type === 'guardrail') {
        // A resumed turn is still the same turn: the output guard runs on the
        // continuation too, so this path needs the same retraction as the
        // initial stream or the blocked text stays on screen until reload.
        if (data.retract) {
          dispatch(
            conversationSlice.actions.retractResponse({
              conversationId,
              index: targetIndex,
            }),
          );
        }
      } else if (data.type === 'error') {
        dispatch(conversationSlice.actions.setStatus('failed'));
        dispatch(
          conversationSlice.actions.raiseError({
            conversationId,
            index: targetIndex,
            ...readStreamError(data),
          }),
        );
      } else if (data.type === 'answer') {
        dispatch(
          updateStreamingQuery({
            conversationId,
            index: targetIndex,
            query: { response: data.answer },
          }),
        );
      }
    },
    idempotencyKey,
  );
  if (signal.aborted) autoApprove?.clear();
  if (
    outcome === 'closed' &&
    !signal.aborted &&
    (getState() as RootState).conversation.conversationId === conversationId
  ) {
    // A competing submission can still be running. Loading a streaming
    // message follows its tail until the result or the next pause.
    const refreshed = await dispatch(
      loadConversation({ id: conversationId, force: true, whileOpen: true }),
    );
    if (
      loadConversation.rejected.match(refreshed) ||
      (!refreshed.payload.stale && !refreshed.payload.data)
    ) {
      const current = (getState() as RootState).conversation;
      if (!signal.aborted && current.conversationId === conversationId) {
        const messageId = current.queries[pausedIndex]?.messageId;
        if (messageId) {
          dispatch(
            tailInFlightMessage({
              messageId,
              index: pausedIndex,
              conversationId,
            }),
          );
        } else {
          // Older streams without a message id have no tail to fall back to.
          // A failed read must not leave the losing answer on screen.
          const calls = current.queries[pausedIndex]?.tool_calls;
          dispatch(
            updateQuery({
              index: pausedIndex,
              query: {
                tool_calls: calls?.filter((call) => !needsDecision(call)),
                notice: i18next.t('personRequests.loadError'),
              },
            }),
          );
          dispatch(conversationSlice.actions.setStatus('idle'));
        }
      }
    }
  }
  // Closed before any frame: the server may still hold the pause, or have
  // taken it and saved the turn as stopped. Its record decides.
  if (outcome === null && signal.aborted) return 'stopped';
  return outcome ?? 'ran';
}

export const conversationSlice = createSlice({
  name: 'conversation',
  initialState,
  reducers: {
    pauseForToolActions,
    expireToolPause: expirePause,
    addQuery(state, action: PayloadAction<Query>) {
      state.queries.push(action.payload);
    },
    setConversation(state, action: PayloadAction<Query[]>) {
      state.queries = action.payload;
    },
    resendQuery(
      state,
      action: PayloadAction<{
        index: number;
        prompt: string;
        keepIdempotencyKey?: boolean;
      }>,
    ) {
      const { index, prompt, keepIdempotencyKey } = action.payload;
      if (index < 0 || index >= state.queries.length) return;

      state.queries.splice(index + 1);
      state.queries[index].prompt = prompt;
      delete state.queries[index].response;
      delete state.queries[index].thought;
      delete state.queries[index].sources;
      delete state.queries[index].tool_calls;
      delete state.queries[index].segments;
      delete state.queries[index].error;
      delete state.queries[index].errorCode;
      delete state.queries[index].errorParams;
      delete state.queries[index].structured;
      delete state.queries[index].schema;
      delete state.queries[index].feedback;
      delete state.queries[index].research;
      // A new run answers it; the old run's files are not this answer's.
      delete state.queries[index].workflow_run_id;
      delete state.queries[index].workflow;
      delete state.queries[index].personRequest;
      // Drop stale WAL refs; the next stream's message_id event repopulates.
      delete state.queries[index].messageId;
      delete state.queries[index].messageStatus;
      delete state.queries[index].requestId;
      delete state.queries[index].lastHeartbeatAt;
      // The new answer's time comes with its stream's message_id event.
      delete state.queries[index].timestamp;
      // Retry keeps the key so the server can dedupe; Edit drops it.
      if (!keepIdempotencyKey) {
        delete state.queries[index].idempotencyKey;
      }
    },
    updateStreamingQuery(
      state,
      action: PayloadAction<{
        conversationId: string | null;
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { conversationId, index, query } = action.payload;
      // Only update if this update is for the current conversation
      if (state.status === 'idle' || state.conversationId !== conversationId)
        return;

      if (query.response != undefined) {
        state.queries[index].response =
          (state.queries[index].response || '') + query.response;
        if (!state.queries[index].segments) state.queries[index].segments = [];
        appendAnswerText(state.queries[index].segments, query.response);
      }

      if (query.structured !== undefined) {
        state.queries[index].structured = query.structured;
      }

      if (query.schema !== undefined) {
        state.queries[index].schema = query.schema;
      }
    },
    updateConversationId(
      state,
      action: PayloadAction<{ query: Partial<Query> }>,
    ) {
      const id = action.payload.query.conversationId ?? null;
      if (id !== state.conversationId) state.conversationName = null;
      state.conversationId = id;
      state.status = 'idle';
    },
    // Sets id without touching status; used mid-stream where the
    // status-flipping updateConversationId would drop later chunks.
    setConversationId(state, action: PayloadAction<string | null>) {
      if (action.payload !== state.conversationId)
        state.conversationName = null;
      state.conversationId = action.payload;
    },
    /** The open chat's name, from its load. */
    setConversationName(state, action: PayloadAction<string | null>) {
      state.conversationName = action.payload;
    },
    updateThought(
      state,
      action: PayloadAction<{
        conversationId: string | null;
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { conversationId, index, query } = action.payload;
      if (state.conversationId !== conversationId) return;

      if (query.thought != undefined) {
        state.queries[index].thought =
          (state.queries[index].thought || '') + query.thought;
        if (!state.queries[index].segments) state.queries[index].segments = [];
        appendThoughtText(state.queries[index].segments, query.thought);
      }
    },
    updateStreamingSource(
      state,
      action: PayloadAction<{
        conversationId: string | null;
        index: number;
        query: Partial<Query>;
      }>,
    ) {
      const { index, query } = action.payload;
      if (query.sources !== undefined)
        state.queries[index].sources = query.sources;
    },
    // Hold (or with ``null`` clear) the user's decision on a waiting approval.
    setToolDecision(
      state,
      action: PayloadAction<{
        callId: string;
        decision: ToolCallsType['local_decision'] | null;
        /** The turn; the latest one holding the call when not given. */
        index?: number;
      }>,
    ) {
      const { callId, decision, index } = action.payload;
      const turn =
        index === undefined
          ? state.queries.findLast((query) =>
              query.tool_calls?.some((c) => c.call_id === callId),
            )
          : state.queries[index];
      const call = turn?.tool_calls?.find((c) => c.call_id === callId);
      if (!call) return;
      if (decision) call.local_decision = decision;
      else delete call.local_decision;
    },
    updateToolCall(state, action) {
      const { index, tool_call } = action.payload;

      if (!state.queries[index].tool_calls) {
        state.queries[index].tool_calls = [];
      }

      const existingIndex = state.queries[index].tool_calls.findIndex(
        (call) => call.call_id === tool_call.call_id,
      );

      if (existingIndex !== -1) {
        const existingCall = state.queries[index].tool_calls[existingIndex];
        const updated = { ...existingCall, ...tool_call };
        if (!needsDecision(updated)) delete updated.local_decision;
        state.queries[index].tool_calls[existingIndex] = updated;
      } else state.queries[index].tool_calls.push(tool_call);

      if (!state.queries[index].segments) state.queries[index].segments = [];
      recordToolCall(state.queries[index].segments, tool_call.call_id);
    },
    // The turn's closing ``tool_calls`` event: a result too large for the
    // model was stored after its ``tool_call`` event went out, so its ref
    // arrives only here. Copies just the ref onto calls already shown.
    setToolResultRefs(
      state,
      action: PayloadAction<{ index: number; toolCalls: unknown }>,
    ) {
      const { index, toolCalls } = action.payload;
      const calls = state.queries[index]?.tool_calls;
      if (!calls || !Array.isArray(toolCalls)) return;
      for (const incoming of toolCalls as Partial<ToolCallsType>[]) {
        if (!incoming?.result_ref) continue;
        const call = calls.find((c) => c.call_id === incoming.call_id);
        if (call) call.result_ref = incoming.result_ref;
      }
    },
    // Records the workflow run id so the answer bubble can render the run's
    // produced artifacts (useRunArtifacts lists them by this id).
    setWorkflowRunId(
      state,
      action: PayloadAction<{
        index: number;
        workflowRunId: string;
        stepTotal?: number | null;
      }>,
    ) {
      const { index, workflowRunId, stepTotal } = action.payload;
      const query = state.queries[index];
      if (!query || !workflowRunId) return;
      // A workflow nested in this one announces its own run; the turn keeps
      // the outer run's id and step count.
      if (query.workflow_run_id && query.workflow_run_id !== workflowRunId)
        return;
      query.workflow_run_id = workflowRunId;
      if (!query.workflow) query.workflow = { steps: [] };
      if (typeof stepTotal === 'number') query.workflow.total = stepTotal;
    },
    // A workflow step started, finished or failed; drives the step progress
    // above the answer (WorkflowRunProgress).
    updateWorkflowStep(
      state,
      action: PayloadAction<{
        index: number;
        step: WorkflowStepEvent;
        at: number;
      }>,
    ) {
      const { index, step, at } = action.payload;
      const query = state.queries[index];
      if (!query || !step?.node_id) return;
      if (!query.workflow) query.workflow = { steps: [] };
      applyWorkflowStep(query.workflow, step, at, query.response);
    },
    // The request a workflow run stopped at: the turn ends at it and the
    // chat shows its card (the stream's ``person_request`` event).
    setPersonRequest(
      state,
      action: PayloadAction<{ index: number; request: unknown }>,
    ) {
      const { index, request } = action.payload;
      const query = state.queries[index];
      const view = readChatRequest(request);
      if (!query || !view) return;
      query.personRequest = view;
    },
    // One item of a loop ended; the loop's step counts it.
    updateWorkflowLoopItem(
      state,
      action: PayloadAction<{ index: number; item: WorkflowLoopItemEvent }>,
    ) {
      const { index, item } = action.payload;
      const workflow = state.queries[index]?.workflow;
      if (!workflow || !item?.node_id) return;
      applyLoopItem(workflow, item);
    },
    updateResearchPlan(
      state,
      action: PayloadAction<{
        index: number;
        plan: ResearchStep[];
        complexity?: string;
      }>,
    ) {
      const { index, plan, complexity } = action.payload;
      if (!state.queries[index].research) {
        state.queries[index].research = {};
      }
      state.queries[index].research!.plan = plan.map((step) => ({
        ...step,
        status: 'pending',
      }));
      if (complexity) {
        state.queries[index].research!.complexity = complexity;
      }
    },
    updateResearchProgress(
      state,
      action: PayloadAction<{
        index: number;
        progress: {
          status?: string;
          step?: number;
          total?: number;
          query?: string;
          elapsed_seconds?: number;
          tokens_used?: number;
        };
      }>,
    ) {
      const { index, progress } = action.payload;
      if (!state.queries[index].research) {
        state.queries[index].research = {};
      }
      const research = state.queries[index].research!;
      if (progress.elapsed_seconds !== undefined) {
        research.elapsed_seconds = progress.elapsed_seconds;
      }
      if (progress.tokens_used !== undefined) {
        research.tokens_used = progress.tokens_used;
      }
      // Update individual step status when step number is present
      if (progress.step !== undefined) {
        if (!research.plan) {
          research.plan = [];
        }
        const stepIndex = progress.step - 1;
        // Dynamically add step if it doesn't exist yet
        while (research.plan.length <= stepIndex) {
          research.plan.push({
            query: progress.query || `Step ${research.plan.length + 1}`,
            status: 'pending',
          });
        }
        if (
          progress.status === 'researching' ||
          progress.status === 'complete'
        ) {
          research.plan[stepIndex].status = progress.status;
        }
        if (progress.query) {
          research.plan[stepIndex].query = progress.query;
        }
        // Keep top-level status as "researching" while steps are running
        research.status = 'researching';
      } else if (progress.status) {
        // Top-level status updates (planning, synthesizing)
        research.status = progress.status;
      }
    },
    updateQuery(
      state,
      action: PayloadAction<{ index: number; query: Partial<Query> }>,
    ) {
      const { index, query } = action.payload;
      state.queries[index] = {
        ...state.queries[index],
        ...query,
      };
    },
    setStatus(state, action: PayloadAction<Status>) {
      state.status = action.payload;
    },
    updateMessageMeta(
      state,
      action: PayloadAction<{
        index: number;
        messageId?: string;
        requestId?: string;
        /** The saved row's ``timestamp``; a resumed turn's stream has none. */
        timestamp?: string;
      }>,
    ) {
      const { index, messageId, requestId, timestamp } = action.payload;
      const query = state.queries[index];
      if (!query) return;
      if (messageId) query.messageId = messageId;
      if (requestId) query.requestId = requestId;
      if (timestamp) query.timestamp = timestamp;
      // Mirror the server-side default so a refresh sees 'pending'.
      if (!query.messageStatus) query.messageStatus = 'pending';
    },
    applyMessageTail(
      state,
      action: PayloadAction<{ index: number; tail: any }>,
    ) {
      const { index, tail } = action.payload;
      const query = state.queries[index];
      if (!query) return;
      // A tail carries the order the server rebuilt from its journal when
      // it has one; otherwise the live order is left alone: dropping it here
      // left the stream reducers rebuilding a partial one from the next
      // delta, which hid every step that came before. It is rendering that
      // decides, per answer, whether the recorded order still accounts for
      // the snapshot or synthesis has to take over.
      const status = tail?.status as MessageStatus | undefined;
      query.messageStatus = status;
      query.lastHeartbeatAt = tail?.last_heartbeat_at ?? query.lastHeartbeatAt;
      // Even a failed run can settle a pause in another tab. Its saved
      // calls (including an empty list) replace our waiting decisions.
      if (
        Array.isArray(tail?.tool_calls) &&
        (tail.tool_calls.length > 0 || isWaitingOnUser(query.tool_calls))
      ) {
        query.tool_calls = tail.tool_calls;
      }
      if (status === 'failed') {
        const stored = readStoredError(
          tail?.error,
          tail?.error_code,
          tail?.error_params,
        );
        query.error = stored.message;
        setErrorDetail(query, stored.code, stored.params);
        if (
          !keepsFailedAnswer(
            stored.code,
            tail?.workflow_run_id ?? query.workflow_run_id,
            tail?.response,
          )
        ) {
          delete query.response;
          return;
        }
      }
      // /tail returns reconstructed partials mid-stream so a second tab
      // can render the in-flight bubble; spinner is driven by status.
      const incomingResponse = tail?.response;
      if (typeof incomingResponse === 'string') {
        query.response = incomingResponse;
      } else if (status === 'complete') {
        query.response = '';
      }
      if (typeof tail?.thought === 'string') {
        query.thought = tail.thought;
      }
      if (Array.isArray(tail?.sources) && tail.sources.length > 0) {
        query.sources = tail.sources;
      }
      // The order the turn streamed in, rebuilt by the server from its
      // journal: without it every tool card renders above the text.
      const tailSegments = hydrateSegments(
        tail?.segments,
        query.response,
        query.thought,
      );
      if (tailSegments) query.segments = tailSegments;
      // A turn followed by polling (another tab's, or the rest of a run
      // after its request was answered) that stopped at an Ask a Person step.
      const personRequest = readChatRequest(tail?.person_request);
      if (personRequest) query.personRequest = personRequest;
      if (typeof tail?.workflow_run_id === 'string' && !query.workflow_run_id)
        query.workflow_run_id = tail.workflow_run_id;
      if (status === 'complete') {
        delete query.error;
        delete query.errorCode;
        delete query.errorParams;
      }
    },
    raiseError(
      state,
      action: PayloadAction<{
        conversationId: string | null;
        index: number;
        message: string;
        /** Why the turn failed (``context_length_exceeded``), when known. */
        code?: string;
        /** The values a curated error was worded from. */
        params?: ErrorParams;
      }>,
    ) {
      const { conversationId, index, message, code, params } = action.payload;
      if (state.conversationId !== conversationId) return;

      state.queries[index].error = message;
      setErrorDetail(state.queries[index], code, params);
    },

    // Non-fatal counterpart to ``raiseError``: records a notice on the query
    // (e.g. some workflow input documents were dropped) WITHOUT setting the
    // 'failed' status, so the turn keeps streaming and can still complete.
    raiseNotice(
      state,
      action: PayloadAction<{
        conversationId: string | null;
        index: number;
        message: string;
      }>,
    ) {
      const { conversationId, index, message } = action.payload;
      if (state.conversationId !== conversationId) return;
      if (!state.queries[index]) return;

      state.queries[index].notice = message;
    },

    retractResponse(
      state,
      action: PayloadAction<{ conversationId: string | null; index: number }>,
    ) {
      // A guardrail tripped after tokens were already rendered. The backend
      // has replaced the persisted message with the block message, so drop the
      // partial answer here too — otherwise the leaked text stays on screen
      // until reload and contradicts what is in the database.
      const { conversationId, index } = action.payload;
      if (state.conversationId !== conversationId) return;
      if (!state.queries[index]) return;

      state.queries[index].response = '';
      state.queries[index].thought = '';
      // The recorded order still holds the blocked text; the backend resets it
      // too. The tool calls stay, as they do on the saved turn.
      delete state.queries[index].segments;
    },

    resetConversation: (state) => {
      state.queries = initialState.queries;
      state.status = initialState.status;
      state.conversationId = initialState.conversationId;
      state.conversationName = initialState.conversationName;
      handleAbort();
    },
  },
  extraReducers(builder) {
    builder
      // A rename from the sidebar or the phone top bar: the open chat's
      // stored name follows, for a chat the sidebar's page doesn't hold.
      .addCase(renameConversation, (state, action) => {
        if (action.payload.id === state.conversationId)
          state.conversationName = action.payload.name;
      })
      // The open chat belongs to the old workspace: close it, as New chat
      // does. Its answer keeps being written on the server.
      .addCase(switchWorkspace, (state) => {
        conversationSlice.caseReducers.resetConversation(state);
      })
      // A run started here ended at its Ask a Person step without going on
      // (its payer, a broken resume, or the request's own end): the server
      // sends the card as it stored it, with why the run stopped, so the
      // open chat shows it without a reload.
      .addCase(sseEventReceived, (state, action) => {
        if (action.payload.type !== 'conversation.request_ended') return;
        const payload = (action.payload.payload || {}) as Record<
          string,
          unknown
        >;
        if (payload.conversation_id !== state.conversationId) return;
        const view = readChatRequest(payload.person_request);
        const query = state.queries.find(
          (q) => q.messageId && q.messageId === payload.message_id,
        );
        if (!view || !query?.personRequest) return;
        if (query.personRequest.id && query.personRequest.id !== view.id)
          return;
        query.personRequest = view;
      })
      .addCase(fetchAnswer.pending, (state) => {
        state.status = 'loading';
        // Sending a new message moves past a turn still waiting on an
        // approval: the server records those calls as never run, and so does
        // this view, so the card can't be approved after the fact.
        state.queries.forEach((query) => {
          query.tool_calls?.forEach((call) => {
            if (isWaitingOnUser([call])) {
              call.status = 'denied';
              call.not_run = 'moved_on';
              delete call.local_decision;
              delete query.error;
              delete query.errorCode;
              delete query.errorParams;
            }
          });
        });
      })
      .addCase(fetchAnswer.rejected, (state, action) => {
        if (action.meta.aborted) {
          state.status = 'idle';
          return;
        }
        state.status = 'failed';
        if (state.queries.length > 0) {
          // Indexed sends (edit/retry) must fail on their own row, not
          // whatever happens to be last.
          const indx = action.meta.arg?.indx;
          const targetIndex =
            indx !== undefined && indx >= 0 && indx < state.queries.length
              ? indx
              : state.queries.length - 1;
          state.queries[targetIndex].error = 'Something went wrong';
        }
      })
      // A decision whose request threw (no connection) must not leave the
      // chat busy: it fails on the turn it was for, as a send does.
      .addCase(submitToolActions.rejected, (state, action) => {
        if (action.meta.aborted) return;
        state.status = 'failed';
        const paused =
          state.queries[action.meta.arg.index ?? lastShownIndex(state.queries)];
        if (paused) paused.error = 'Something went wrong';
      });
  },
});

export const selectQueries = (state: RootState) => state.conversation.queries;

export const selectStatus = (state: RootState) => state.conversation.status;

/** The open chat's name from its load; null for a new chat. */
export const selectConversationName = (state: RootState) =>
  state.conversation.conversationName ?? null;

const NO_CALLS: ToolCallsType[] = [];

/**
 * The calls of the latest turn holding ``callId``. Shared and embedded views
 * render the approval cards without the chat slice, and get none.
 */
export const selectTurnToolCalls = (
  state: RootState,
  callId: string,
): ToolCallsType[] =>
  (state.conversation?.queries ?? []).findLast((query) =>
    query.tool_calls?.some((call) => call.call_id === callId),
  )?.tool_calls ?? NO_CALLS;

export const {
  expireToolPause,
  addQuery,
  updateQuery,
  resendQuery,
  updateStreamingQuery,
  updateConversationId,
  updateThought,
  updateStreamingSource,
  updateToolCall,
  setToolDecision,
  setToolResultRefs,
  setWorkflowRunId,
  updateWorkflowStep,
  updateWorkflowLoopItem,
  setPersonRequest,
  updateResearchPlan,
  updateResearchProgress,
  setConversation,
  setConversationId,
  setStatus,
  raiseError,
  raiseNotice,
  retractResponse,
  resetConversation,
  applyMessageTail,
  updateMessageMeta,
} = conversationSlice.actions;
export default conversationSlice.reducer;

// Listener (not a reducer) so a scheduled message appended to the open
// chat can dispatch loadConversation + sidebar refresh.
/** How long a continuation that landed mid-stream waits for the stream to end. */
export const CONTINUATION_REFRESH_WAIT_MS = 10 * 60 * 1000;

export const conversationListenerMiddleware = createListenerMiddleware();

let listRefresh: Promise<void> | null = null;
let listRefreshAgain = false;

/**
 * Refresh the sidebar list for an event or an answer's end, one fetch at a
 * time. A refresh asked for while one runs folds into a single follow-up
 * fetch, so a burst of events (a replayed backlog, several chats finishing)
 * costs two requests and an older list never lands over a newer one; a
 * `conversation.renamed` that arrives meanwhile gets a list read after the
 * title. A failed fetch keeps the list on screen, and a list that answers
 * after a workspace switch is dropped.
 *
 * Args:
 *   getState: The store's state getter; the token is read at each fetch.
 *   dispatch: The store's dispatch.
 *
 * Returns:
 *   A promise that settles once the list is current, follow-up included.
 */
function refreshConversationList(
  getState: () => unknown,
  dispatch: (action: ReturnType<typeof receiveConversations>) => unknown,
): Promise<void> {
  if (listRefresh) {
    listRefreshAgain = true;
    return listRefresh;
  }
  listRefresh = (async () => {
    try {
      do {
        listRefreshAgain = false;
        const { token } = (getState() as RootState).preference;
        // A list read before a switch is the old workspace's.
        const workspace = captureWorkspace();
        try {
          const fetched = await getConversations(token);
          if (fetched.data && workspace.isCurrent())
            dispatch(receiveConversations(fetched));
        } catch (error) {
          console.error('conversations refresh failed', error);
        }
      } while (listRefreshAgain);
    } finally {
      listRefresh = null;
    }
  })();
  return listRefresh;
}

conversationListenerMiddleware.startListening({
  actionCreator: sseEventReceived,
  effect: async (action: PayloadAction<SSEEvent>, listenerApi) => {
    const envelope = action.payload;
    // A one-time scheduled run, or a continuation turn after a background
    // job (or a monitor, a trigger or an approval) woke the agent.
    if (
      envelope.type !== 'schedule.message.appended' &&
      envelope.type !== 'conversation.continued'
    )
      return;
    const payload = (envelope.payload || {}) as Record<string, unknown>;
    const conversationId =
      (payload.conversation_id as string | undefined) || '';
    if (!conversationId) return;

    const state = listenerApi.getState() as RootState;

    // Skip mid-stream: loadConversation -> updateConversationId flips status
    // to 'idle', and the next SSE chunk dies on the 'idle' guard in
    // updateStreamingQuery. Defer the refresh to the user's next navigation.
    const streamingHere =
      state.conversation.conversationId === conversationId &&
      state.conversation.status === 'loading';
    if (
      state.conversation.conversationId === conversationId &&
      state.conversation.status !== 'loading'
    ) {
      listenerApi.dispatch(
        loadConversation({ id: conversationId, force: true }),
      );
    }

    // Refresh sidebar; server reorders by updated_at which just bumped.
    await refreshConversationList(listenerApi.getState, listenerApi.dispatch);

    // A continuation that landed while the user's own answer streamed shows
    // once that stream ends, if the chat is still open.
    if (streamingHere && envelope.type === 'conversation.continued') {
      const ended = await listenerApi.condition(
        (_, current) =>
          (current as RootState).conversation.status !== 'loading',
        CONTINUATION_REFRESH_WAIT_MS,
      );
      const after = listenerApi.getState() as RootState;
      if (ended && after.conversation.conversationId === conversationId) {
        listenerApi.dispatch(
          loadConversation({ id: conversationId, force: true }),
        );
      }
    }
  },
});

// Another tab answered or moved past a paused turn, or its deadline passed.
// Never replace a local stream with a snapshot that would drop later chunks.
conversationListenerMiddleware.startListening({
  actionCreator: sseEventReceived,
  effect: async (action: PayloadAction<SSEEvent>, listenerApi) => {
    const envelope = action.payload;
    if (envelope.type !== 'tool.approval.cleared') return;
    const payload = (envelope.payload || {}) as Record<string, unknown>;
    if (!APPROVAL_RETIRED_REASONS.has(String(payload.reason ?? ''))) return;
    const conversationId =
      (payload.conversation_id as string | undefined) || envelope.scope?.id;
    const state = listenerApi.getState() as RootState;
    if (!conversationId || state.conversation.conversationId !== conversationId)
      return;
    if (payload.reason === 'decided') {
      // A decision event also reaches the tab that sent it. Its own stream
      // already has the result. Only refresh another tab still showing the
      // matching cards, even when the stream's end left its status idle.
      const waiting = state.conversation.queries.some(
        (query) =>
          (!payload.message_id || query.messageId === payload.message_id) &&
          query.tool_calls?.some(needsDecision),
      );
      if (!waiting || state.conversation.status === 'loading') return;
    }
    if (state.conversation.status === 'loading') {
      const ended = await listenerApi.condition(
        (_, current) =>
          (current as RootState).conversation.status !== 'loading',
        CONTINUATION_REFRESH_WAIT_MS,
      );
      const after = listenerApi.getState() as RootState;
      if (!ended || after.conversation.conversationId !== conversationId)
        return;
    }
    listenerApi.dispatch(
      loadConversation({
        id: conversationId,
        force: true,
        whileOpen: true,
        unlessStreaming: true,
      }),
    );
  },
});

// A new chat is on the server, named after its question, from its answer's
// first event: list it in the sidebar then, so it shows with its working mark
// while it answers, not only once the answer ends. This tab's stream names it
// (setConversationId); a chat started in another tab arrives as
// `message.started`. One list refresh per chat, whichever comes first.
const listingConversations = new Set<string>();

async function listNewConversation(
  conversationId: string,
  getState: () => unknown,
  dispatch: (action: ReturnType<typeof receiveConversations>) => unknown,
): Promise<void> {
  const state = getState() as RootState;
  const listed = state.preference.conversations.data?.some(
    (chat) => chat.id === conversationId,
  );
  if (listed || listingConversations.has(conversationId)) return;
  listingConversations.add(conversationId);
  try {
    await refreshConversationList(getState, dispatch);
  } finally {
    listingConversations.delete(conversationId);
  }
}

conversationListenerMiddleware.startListening({
  actionCreator: conversationSlice.actions.setConversationId,
  effect: async (action, listenerApi) => {
    if (!action.payload) return;
    await listNewConversation(
      action.payload,
      listenerApi.getState,
      listenerApi.dispatch,
    );
  },
});

conversationListenerMiddleware.startListening({
  actionCreator: sseEventReceived,
  effect: async (action: PayloadAction<SSEEvent>, listenerApi) => {
    const envelope = action.payload;
    const payload = (envelope.payload || {}) as Record<string, unknown>;
    const conversationId = String(payload.conversation_id ?? '');
    if (!conversationId) return;
    if (envelope.type === 'message.started') {
      // An answer this tab is not streaming started in the chat it shows: a
      // continuation after a background job, the rest of a workflow run once
      // its request was answered, or a turn from another tab. Loading the
      // chat picks its in-flight message up and tails it, so it streams here
      // and can be stopped. Never mid-stream (see above): one that starts
      // while this tab streams its own answer is picked up once that ends.
      const messageId = String(payload.message_id ?? '');
      const shownHere = (state: RootState) =>
        state.conversation.conversationId === conversationId &&
        !state.conversation.queries.some(
          (query) => query.messageId === messageId,
        );
      const load = () =>
        listenerApi.dispatch(
          loadConversation({
            id: conversationId,
            force: true,
            unlessStreaming: true,
            whileOpen: true,
          }),
        );
      const isStreaming = (state: RootState) =>
        state.conversation.status === 'loading';
      const state = listenerApi.getState() as RootState;
      const streaming = isStreaming(state);
      if (messageId && shownHere(state) && !streaming) load();
      await listNewConversation(
        conversationId,
        listenerApi.getState,
        listenerApi.dispatch,
      );
      if (messageId && shownHere(state) && streaming) {
        // The stream may have ended while the list loaded: a condition only
        // sees the actions after it, so it would wait for the next one.
        const now = listenerApi.getState() as RootState;
        if (!isStreaming(now)) {
          if (shownHere(now)) load();
          return;
        }
        const ended = await listenerApi.condition(
          (_, current) =>
            (current as RootState).conversation.status !== 'loading',
          CONTINUATION_REFRESH_WAIT_MS,
        );
        // This tab's own answer carries the id by now; another's does not.
        if (ended && shownHere(listenerApi.getState() as RootState)) load();
      }
    } else if (envelope.type === 'message.finished') {
      // An answer that ended while the user was elsewhere is marked unread
      // on the server; refresh the list for its mark. The chat this tab
      // shows needs none while the user looks at it: nothing was marked.
      // Unwatched, it may have been, by an answer from another tab or device
      // that this tab never streamed. "Shows" is what presence reports (the
      // route), not the last chat in state: on /settings that one is unwatched.
      const state = listenerApi.getState() as RootState;
      const shown = shownConversationId(
        typeof window === 'undefined' ? '/' : window.location.pathname,
        state.conversation.conversationId,
        state.conversation.status === 'loading',
      );
      if (shown === conversationId && isPageAttended()) return;
      await refreshConversationList(listenerApi.getState, listenerApi.dispatch);
    } else if (envelope.type === 'conversation.renamed') {
      // The generated title, saved after the answer ended. It replaces the
      // question-prefix name it names as `previous`: a chat the user renamed
      // meanwhile (an event replayed after the stream dropped) keeps its
      // name. A chat not listed yet, or a list fetch that read before the
      // title, gets a list that holds it.
      const name = String(payload.name ?? '');
      if (!name) return;
      const previous =
        typeof payload.previous === 'string' ? payload.previous : null;
      const chat = (
        listenerApi.getState() as RootState
      ).preference.conversations.data?.find((c) => c.id === conversationId);
      if (chat && (previous === null || chat.name === previous)) {
        listenerApi.dispatch(renameConversation({ id: conversationId, name }));
      }
      if (!chat || listRefresh) {
        await refreshConversationList(
          listenerApi.getState,
          listenerApi.dispatch,
        );
      }
    }
  },
});
