import { envVar } from '@/env';
import {
  AsyncThunkPayloadCreator,
  createAsyncThunk,
  createListenerMiddleware,
  createSelector,
  createSlice,
  isAnyOf,
  PayloadAction,
} from '@reduxjs/toolkit';

import type { Agent } from '../agents/types';
import activityService from '../api/services/activityService';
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
  setSelectedAgent,
} from '../preferences/preferenceSlice';
import type { RootState } from '../store';
import {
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
  QueuedMessage,
  ResearchStep,
  Status,
  SteeringNote,
} from './conversationModels';
import {
  findQuestionCall,
  type QuestionAction,
  resumeQuestionCall,
} from './questionCall';
import { lastShownIndex } from './shownQueries';
import { ToolCallsType } from './types';
import { readJobArtifacts } from './artifactChips';
import {
  applyLoopItem,
  applyWorkflowStep,
  WorkflowLoopItemEvent,
  WorkflowStepEvent,
} from './workflowProgress';

// Maps a server message dict into the client ``Query`` shape. Only
// terminal ``complete`` rows expose ``response``; non-terminal rows
// would carry the WAL placeholder text, which must never render.
// ``failed`` rows surface as ``error`` so they pick up Retry.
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

  if (
    isTerminalComplete ||
    (isFailed &&
      (metadata.error_code === 'time_limit' ||
        metadata.execution_outcome === 'failed'))
  ) {
    query.response = raw?.response ?? '';
    // The order the parts streamed in, saved with the message.
    query.segments = hydrateSegments(
      raw?.segments ?? metadata.segments,
      query.response,
      query.thought,
    );
  }
  if (isFailed && metadata.execution_outcome === 'failed') {
    // A continuation that failed kept the output it produced. The workflow's
    // steps are not hydrated, so mark the row: its answer renders beside the
    // error even without them.
    query.retainedOutput = true;
  }
  if (isFailed) {
    const stored = readStoredError(
      metadata.error,
      metadata.error_code,
      metadata.error_params,
    );
    query.error = stored.message;
    setErrorDetail(query, stored.code, stored.params);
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
  queuedMessages: [],
  queueScope: `draft:${newIdempotencyKey()}`,
  stopRequestedScopes: [],
  steering: [],
};

const USE_V1_API = envVar('VITE_USE_V1_API') === 'true';

function steeringOutcomeKey(messageId: string | undefined, id: string) {
  return JSON.stringify([messageId ?? null, id]);
}

type SteeringPromotions = { consumed: string[]; queued: QueuedMessage[] };

function steeringPromotionsKey(scope: string) {
  return `docsgpt:steering-promotions:${scope}`;
}

function readSteeringPromotions(scope: string): SteeringPromotions | undefined {
  try {
    const stored = sessionStorage.getItem(steeringPromotionsKey(scope));
    if (stored) {
      const parsed = JSON.parse(stored) as SteeringPromotions;
      if (Array.isArray(parsed?.consumed) && Array.isArray(parsed?.queued))
        return {
          consumed: parsed.consumed.filter((key) => typeof key === 'string'),
          queued: parsed.queued.filter(
            (item) =>
              item?.fromSteering === true &&
              item.scope === scope &&
              typeof item.id === 'string' &&
              typeof item.text === 'string',
          ),
        };
    }
  } catch {
    // The active Redux queue still works when browser storage is unavailable.
  }
}

let abortController: AbortController | null = null;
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
  // The user's intent stands even while the server takes its time: record it
  // before the request, so an ``end`` that lands meanwhile does not start a
  // queued follow-up on its own.
  if (conversation.status === 'loading')
    dispatch(conversationSlice.actions.requestStop());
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
    // An accepted Stop ends a steerable stream on the server. Keep listening
    // for its steering outcomes before the terminal frame.
    if (taken && controller && conversation.queries[index]?.steeringSupported)
      return;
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

/**
 * The steer endpoint's stable refusal codes. They are translated by the
 * composer; anything else the server sends falls back to a generic refusal.
 */
export const STEER_REFUSAL_CODES = [
  'unauthorized',
  'instruction_required',
  'instruction_too_long',
  'steering_id_invalid',
  'message_not_found',
  'answer_not_running',
  'steering_queue_full',
  'steering_closed',
  'steering_not_supported',
  'steering_unavailable',
] as const;

export type SteerRefusalCode = (typeof STEER_REFUSAL_CODES)[number];

/** Whether ``code`` is one of the backend's known steering refusal codes. */
export const isSteerRefusalCode = (code: unknown): code is SteerRefusalCode =>
  typeof code === 'string' &&
  (STEER_REFUSAL_CODES as readonly string[]).includes(code);

/**
 * How "Steer now" went. Only `accepted` clears the composer: a refusal keeps
 * the draft with a translated reason, and `unknown` (the deadline passed)
 * keeps it because the instruction may or may not have been queued.
 */
export type SteerResult = {
  accepted: boolean;
  /** The server's refusal code, when it sent a known one. */
  code?: SteerRefusalCode;
  /** The request stalled: acceptance could not be confirmed either way. */
  unknown?: boolean;
};

/**
 * Send an instruction to the answer that is being written ("Steer now").
 *
 * The run is never restarted: the server stores the instruction under the
 * running message's id, and the run reads it at its next safe step.
 */
export const steerAnswer = createAsyncThunk<
  SteerResult,
  { instruction: string }
>(
  'conversation/steerAnswer',
  async ({ instruction }, { dispatch, getState }) => {
    const text = instruction.trim();
    const state = getState() as RootState;
    const { queries, status, conversationId, steering } = state.conversation;
    // The answer being written is the chat's last turn.
    const messageId = queries[queries.length - 1]?.messageId;
    if (!text || status !== 'loading' || !messageId) return { accepted: false };
    const retry = steering.find(
      (note) =>
        note.messageId === messageId && note.text === text && note.retryable,
    );
    const steeringId = retry?.id ?? newIdempotencyKey();
    const originConversationId = conversationId;
    const originMessageId = messageId;
    // Record the note only in the chat and answer it was sent to; a switch or
    // a new answer in the meantime must not attach it elsewhere.
    const noteIn = (unconfirmed: boolean) => {
      const after = (getState() as RootState).conversation;
      const lastMessageId = after.queries[after.queries.length - 1]?.messageId;
      // Preserve an acknowledgement that arrived before the POST returned.
      if (
        after.conversationId !== originConversationId ||
        lastMessageId !== originMessageId
      )
        return;
      dispatch(
        conversationSlice.actions.addSteeringNote({
          id: steeringId,
          text,
          messageId: originMessageId,
          retryable: unconfirmed,
          unconfirmed: unconfirmed || after.status !== 'loading',
        }),
      );
    };
    try {
      const response = await conversationService.steerMessage(
        messageId,
        text,
        state.preference.token,
        steeringId,
      );
      if (!response?.ok) {
        // Keep the draft and hand the caller the stable code to translate.
        // The body has already been read by the service under its deadline.
        const refusal = response as { code?: unknown } | undefined;
        if (refusal?.code === 'steering_unavailable') {
          noteIn(true);
          return { accepted: false, unknown: true, code: refusal.code };
        }
        if (retry)
          dispatch(conversationSlice.actions.settleSteeringRetry(steeringId));
        return {
          accepted: false,
          ...(isSteerRefusalCode(refusal?.code) ? { code: refusal.code } : {}),
        };
      }
    } catch (error) {
      if ((error as { name?: string })?.name === 'AbortError') {
        // The deadline passed: the instruction may or may not be queued.
        // Say so where it was sent and leave the draft for the user.
        noteIn(true);
        return { accepted: false, unknown: true };
      }
      console.error('steering the running answer failed', error);
      noteIn(true);
      return { accepted: false, unknown: true };
    }
    // The server accepted the instruction; success stands either way.
    noteIn(false);
    return { accepted: true };
  },
);

// Loads a conversation and applies it to the slice. Returns
// ``{data, stale}``: ``stale`` true means a newer load has superseded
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
};

let loadSeq = 0;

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
>('loadConversation', async (args, { dispatch, getState }) => {
  const { id, force, resolveAgent, unlessStreaming, whileOpen } = args;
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
  if (seq !== loadSeq || !workspace.isCurrent()) {
    return { data: null, stale: true };
  }
  if (!response.ok) {
    return { data: null, stale: false };
  }
  const data = await response.json();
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

  // A later loadConversation has been issued; drop our writes so its
  // result wins, and tell the caller not to navigate off our return.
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
  const promotions =
    data.steering_owner === true ? readSteeringPromotions(id) : undefined;
  if (promotions)
    dispatch(
      conversationSlice.actions.restoreSteeringPromotions({
        scope: id,
        promotions,
      }),
    );
  if (Array.isArray(data.unapplied_steering)) {
    for (const item of data.unapplied_steering) {
      if (typeof item?.message_id !== 'string') continue;
      dispatch(
        conversationSlice.actions.applySteeringOutcomes({
          messageId: item.message_id,
          outcomes: [item.outcome],
        }),
      );
    }
  }

  // Only tail the trailing message; earlier in-flight rows are rare.
  const lastIdx = mappedQueries.length - 1;
  const lastQuery = mappedQueries[lastIdx];
  if (lastQuery && lastQuery.messageId && isInFlightMessage(lastQuery)) {
    dispatch(
      tailInFlightMessage({
        messageId: lastQuery.messageId,
        index: lastIdx,
        conversationId: id,
      }),
    );
  }
  // A queued follow-up waits for the answer it was lined up behind. If that
  // answer finished while the user was in another chat, its terminal outcome
  // is known only here: start the queue on a confirmed success, never after a
  // stop, a failure, or a pause. A stop pressed for this chat still holds,
  // wherever the user has been since.
  const lastRaw = (data.queries || [])[lastIdx];
  const finishedCleanly =
    lastQuery?.messageStatus === 'complete' &&
    !lastQuery.personRequest &&
    !isWaitingOnUser(lastQuery.tool_calls) &&
    !lastRaw?.metadata?.execution_outcome;
  if (
    finishedCleanly &&
    !(getState() as RootState).conversation.stopRequestedScopes.includes(id)
  )
    dispatch(conversationSlice.actions.queueReady(id));
  return { data, stale: false };
});

type FetchAnswerArgs = {
  question: string;
  indx?: number;
  attachmentIds?: string[];
  /** Ignore a queued send's late failure after its chat was switched. */
  queueScope?: string;
};

type FetchAnswerResult = Answer & {
  submissionRefused?: boolean;
  submissionUnknown?: boolean;
};

export const fetchAnswer = createAsyncThunk<FetchAnswerResult, FetchAnswerArgs>(
  'fetchAnswer',
  streamed(answerQuestion),
);

/** Send one queued message from the chat it belongs to, once. */
export const sendQueuedMessage = createAsyncThunk<
  void,
  { id: string; scope?: string; resend?: boolean }
>(
  'conversation/sendQueuedMessage',
  async ({ id, scope, resend }, { dispatch, getState }) => {
    const state = (getState() as RootState).conversation;
    const owner = scope ?? state.queueScope;
    if (state.queueScope !== owner) return;
    const queued = state.queuedMessages.find(
      (message) => message.id === id && message.scope === owner,
    );
    if (!queued || queued.editing) return;
    // An explicit retry can replace the active stream through the normal
    // abort-and-send path.
    const replaceActive =
      resend && queued.uncertain && state.status === 'loading';
    if (state.status !== 'idle' && state.status !== 'failed' && !replaceActive)
      return;
    // An earlier send's outcome is unknown: resending on its own could start
    // a second turn. Only the user, asking again explicitly, sends it.
    if (queued.uncertain && !resend) return;
    dispatch(
      queued.fromSteering
        ? conversationSlice.actions.beginQueuedSend(queued)
        : conversationSlice.actions.removeQueuedMessage(id),
    );
    // The messages around it, so a failed send goes back where it was queued
    // even if either side was removed while it was out.
    const at = state.queuedMessages.indexOf(queued);
    const before = at > 0 ? state.queuedMessages[at - 1].id : undefined;
    const after = at >= 0 ? state.queuedMessages[at + 1]?.id : undefined;
    // Only this queued message's own files travel with it: nothing from the
    // composer now, and nothing is consumed from it.
    const attachmentIds = (queued.attachments ?? []).map((file) => file.id);
    dispatch(
      addQuery({
        prompt: queued.text,
        attachments: queued.attachments ?? [],
        idempotencyKey: queued.id,
      }),
    );
    const result = await dispatch(
      fetchAnswer({
        question: queued.text,
        attachmentIds,
        queueScope: owner,
      }),
    );
    // A failed or interrupted send keeps the original idempotency key, so a
    // retry cannot create a duplicate server turn if the first request landed.
    if (fetchAnswer.rejected.match(result)) {
      // A connection failure leaves it unknown whether the server began the
      // turn; a pre-stream refusal never did.
      dispatch(
        conversationSlice.actions.rollbackQueuedSend({
          item: { ...queued, uncertain: !result.meta.aborted },
          before,
          after,
        }),
      );
    } else if (
      fetchAnswer.fulfilled.match(result) &&
      result.payload.submissionRefused
    ) {
      dispatch(
        conversationSlice.actions.rollbackQueuedSend({
          item: queued,
          before,
          after,
        }),
      );
    } else if (
      fetchAnswer.fulfilled.match(result) &&
      result.payload.submissionUnknown
    ) {
      // The stream closed before the server named the turn: it may have
      // started, so only the user's explicit "Send now" resends it.
      dispatch(
        conversationSlice.actions.rollbackQueuedSend({
          item: { ...queued, uncertain: true },
          before,
          after,
        }),
      );
    }
    if (queued.fromSteering)
      dispatch(conversationSlice.actions.finishSteeringFollowUp(id));
  },
);

async function answerQuestion(
  arg: FetchAnswerArgs,
  {
    dispatch,
    getState,
  }: Parameters<AsyncThunkPayloadCreator<Answer, FetchAnswerArgs>>[1],
  signal: AbortSignal,
): Promise<FetchAnswerResult> {
  let submissionRefused = false;
  let submissionUnknown = false;
  // Whether the server confirmed the turn at all: a named message, or a
  // terminal frame. A stream that closes without either leaves the send's
  // outcome unknown.
  let sawMessageId = false;
  let sawTerminalFrame = false;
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
    state.preference.selectedModel?.id;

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

  const ownsTurn = () => {
    const current = (getState() as RootState).conversation;
    return (
      !signal.aborted &&
      current.conversationId === currentConversationId &&
      current.queries[targetIndexForKey]?.idempotencyKey === idempotencyKey
    );
  };
  const completeTurn = (outcome?: string) => {
    const current = (getState() as RootState).conversation;
    if (
      signal.aborted ||
      current.status !== 'loading' ||
      lastShownIndex(current.queries) !== targetIndexForKey
    )
      return;
    if (outcome || current.queries[targetIndexForKey]?.personRequest) {
      dispatch(conversationSlice.actions.setStatus('idle'));
    } else {
      dispatch(conversationSlice.actions.answerCompleted());
    }
  };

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
          if (ownsTurn()) {
            if (data.type === 'end') {
              completeTurn();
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
              const currentState = getState() as RootState;
              if (currentState.conversation.conversationId === null) {
                dispatch(conversationSlice.actions.setConversationId(data.id));
                currentConversationId = data.id;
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
            } else if (data.type === 'tool_calls_pending') {
              dispatch(
                conversationSlice.actions.setStatus('awaiting_tool_actions'),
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
      );
    } else if (envVar('VITE_API_STREAMING') === 'true') {
      await handleFetchAnswerSteaming(
        question,
        signal,
        state.preference.token,
        state.preference.selectedDocs || [],
        currentConversationId,
        state.preference.prompt.id,
        (event) => {
          const data = JSON.parse(event.data);
          submissionRefused ||= data.submissionRefused === true;
          if (data.type === 'message_id') sawMessageId = true;
          if (
            data.type === 'end' ||
            (data.type === 'error' && data.code !== CONNECTION_LOST)
          )
            sawTerminalFrame = true;
          const targetIndex = indx ?? state.conversation.queries.length - 1;

          // Live Redux check; the closure ``state`` is a stale snapshot.
          if (ownsTurn()) {
            if (data.type === 'end') {
              completeTurn(data.outcome);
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
                // Like the ``message_id`` branch: keep status='loading' so
                // later chunks still land, and track the id for them.
                dispatch(conversationSlice.actions.setConversationId(data.id));
                currentConversationId = data.id;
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
                  steeringSupported: data.steering_supported === true,
                  requestId: data.request_id,
                  timestamp: data.timestamp,
                }),
              );
              if (
                currentConversationId &&
                Array.isArray(data.retired_steering_ids)
              ) {
                for (const messageId of data.retired_steering_ids) {
                  if (typeof messageId === 'string')
                    dispatch(
                      recoverSupersededSteering({
                        messageId,
                        conversationId: currentConversationId,
                      }),
                    );
                }
              }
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
            } else if (data.type === 'tool_calls_pending') {
              dispatch(
                conversationSlice.actions.setStatus('awaiting_tool_actions'),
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
              (data.code === CONNECTION_LOST ||
                (data.code === 'message_missing' &&
                  (getState() as RootState).conversation.queries[targetIndex]
                    ?.steeringSupported)) &&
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
            } else if (data.type === 'steering') {
              dispatch(
                conversationSlice.actions.applySteeringOutcomes({
                  messageId: (getState() as RootState).conversation.queries[
                    targetIndex
                  ]?.messageId,
                  outcomes: [data],
                }),
              );
            } else if (data.type === 'error') {
              // set status to 'failed'
              dispatch(conversationSlice.actions.setStatus('failed'));
              dispatch(
                conversationSlice.actions.raiseError({
                  conversationId: currentConversationId,
                  index: targetIndex,
                  ...readStreamError(data),
                }),
              );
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
      );
      submissionUnknown =
        !submissionRefused &&
        !signal.aborted &&
        !sawMessageId &&
        !sawTerminalFrame;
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
      );
      if (answer && ownsTurn() && !signal.aborted) {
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
            adoptDraftQueue: true,
          }),
        );
        // Through the shared refresh, so a generated title announced while
        // it runs gets a list read after it (see refreshConversationList).
        void refreshConversationList(getState, dispatch);
        dispatch(conversationSlice.actions.answerCompleted());
      }
    }
  }
  return {
    submissionRefused,
    submissionUnknown,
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

// Tail-polls the placeholder until terminal status, navigation away,
// or hard timeout. First poll fires immediately so rows that are
// already terminal resolve without delay.
const TAIL_POLL_INTERVAL_MS = 2000;
const TAIL_MAX_POLL_DURATION_MS = 10 * 60 * 1000;

/** The error code of a decision for an approval that is no longer waiting. */
export const NOT_PENDING_CODE = 'tool_call_not_pending';

/** Why a ``tool.approval.cleared`` means the open chat shows a stale approval. */
const APPROVAL_RETIRED_REASONS = new Set(['moved_on', 'expired']);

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

/** Recover a replaced turn without changing the replacement's status or output. */
const recoverSupersededSteering = createAsyncThunk<
  void,
  { messageId: string; conversationId: string }
>(
  'recoverSupersededSteering',
  async ({ messageId, conversationId }, { dispatch, getState }) => {
    const { token } = (getState() as RootState).preference;
    const deadline = Date.now() + TAIL_MAX_POLL_DURATION_MS;
    while (
      Date.now() < deadline &&
      (getState() as RootState).conversation.conversationId === conversationId
    ) {
      try {
        const response = await conversationService.tailMessage(
          messageId,
          token,
        );
        if (response.status === 404) return;
        if (response.ok) {
          const tail = await response.json();
          if (tail.status !== 'superseded') return;
          if (!tail.steering_pending) {
            if (
              (getState() as RootState).conversation.conversationId ===
              conversationId
            ) {
              dispatch(
                conversationSlice.actions.applySteeringOutcomes({
                  messageId,
                  outcomes: tail.steering_outcomes,
                  superseded: true,
                }),
              );
            }
            return;
          }
        }
      } catch {
        // Retry an interrupted poll within the normal tail deadline.
      }
      await new Promise((resolve) =>
        setTimeout(resolve, TAIL_POLL_INTERVAL_MS),
      );
    }
  },
);

export const tailInFlightMessage = createAsyncThunk<
  void,
  { messageId: string; index: number; conversationId: string }
>(
  'tailInFlightMessage',
  async ({ messageId, index, conversationId }, { dispatch, getState }) => {
    const initialState = getState() as RootState;
    const token = initialState.preference.token;
    const start = Date.now();
    dispatch(conversationSlice.actions.setStatus('loading'));

    while (Date.now() - start < TAIL_MAX_POLL_DURATION_MS) {
      const cur = (getState() as RootState).conversation.conversationId;
      if (cur !== conversationId) return;

      let resp: Response;
      try {
        resp = await conversationService.tailMessage(messageId, token);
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
      // The user may have opened another chat, or a newer answer may own
      // this row, while the request was out: leave their state alone.
      const now = (getState() as RootState).conversation;
      if (
        now.conversationId === conversationId &&
        data.status === 'superseded'
      ) {
        if (data.steering_pending)
          dispatch(recoverSupersededSteering({ messageId, conversationId }));
        else
          dispatch(
            conversationSlice.actions.applySteeringOutcomes({
              messageId,
              outcomes: data.steering_outcomes,
              superseded: true,
            }),
          );
        if (
          !abortController &&
          now.queries[index]?.messageId === messageId &&
          lastShownIndex(now.queries) === index
        ) {
          dispatch(conversationSlice.actions.setStatus('idle'));
          dispatch(
            loadConversation({
              id: conversationId,
              force: true,
              whileOpen: true,
              unlessStreaming: true,
            }),
          );
        }
        return;
      }
      if (
        now.conversationId !== conversationId ||
        now.queries[index]?.messageId !== messageId
      )
        return;
      dispatch(
        conversationSlice.actions.applyMessageTail({ index, tail: data }),
      );

      if (lastShownIndex(now.queries) !== index) return;
      const status = data?.status as MessageStatus | undefined;
      if (isWaitingOnUser(data?.tool_calls)) {
        dispatch(conversationSlice.actions.setStatus('awaiting_tool_actions'));
        return;
      }
      if (status === 'complete' || status === 'failed') {
        // A tail that ends complete is a finished answer, not merely an idle
        // chat: a queued follow-up may start from it.
        if (status === 'complete' && !data.outcome && !data.person_request)
          dispatch(conversationSlice.actions.answerCompleted());
        else if (status === 'complete')
          dispatch(conversationSlice.actions.setStatus('idle'));
        else dispatch(conversationSlice.actions.setStatus('failed'));
        return;
      }
      await new Promise((r) => setTimeout(r, TAIL_POLL_INTERVAL_MS));
    }
    // Hard timeout: drop status to idle so the user can interact again.
    dispatch(conversationSlice.actions.setStatus('idle'));
  },
);

/** A remote device's command approved with "don't ask again". */
type AutoApprove = { callId: string; deviceId: string; command: string };

type SubmitToolActionsArgs = {
  toolActions: ToolAction[];
  // The paused turn; the latest shown turn when not given.
  index?: number;
  // Auto-approved on their device once the server takes the request.
  autoApprove?: AutoApprove[];
};

/** Let each device run its approved command without asking again. */
async function registerAutoApprove(
  commands: AutoApprove[],
  token: string | null,
): Promise<void> {
  for (const { deviceId, command } of commands) {
    try {
      await devicesService.addAutoApprovePattern(deviceId, command, token);
    } catch (err) {
      console.error('auto-approve register failed', err);
    }
  }
}

/**
 * How a tool-actions request went: `ran` once the server took it (the resumed
 * run may still fail later) or the pause was already over (the turn reloads),
 * `refused` when it was turned away before anything ran (an error frame
 * first: a 400, a 429), `lost` when the connection dropped before the server
 * answered, so it may or may not have taken it.
 */
export type ToolActionsOutcome = 'ran' | 'refused' | 'lost';

export const submitToolActions = createAsyncThunk<
  ToolActionsOutcome,
  SubmitToolActionsArgs
>('submitToolActions', streamed(sendToolActions));

/**
 * The latest turn holding ``callId`` (a provider may reuse a call id across
 * turns) and its calls still waiting on an approval or a Connect card.
 */
function approvalTurn(
  queries: Query[],
  callId: string,
): { index: number; waiting: ToolCallsType[] } | null {
  const index = queries.findLastIndex((query) =>
    query.tool_calls?.some((call) => call.call_id === callId),
  );
  if (index === -1) return null;
  return {
    index,
    waiting: (queries[index].tool_calls ?? []).filter(
      (call) => call.status === 'awaiting_approval',
    ),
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
      const { decision, comment } = call.local_decision!;
      return {
        call_id: call.call_id,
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
    // The commands to auto-approve on their device once this is taken.
    const autoApprove = turn.waiting.flatMap((call): AutoApprove[] => {
      const command = call.arguments?.command;
      return call.local_decision!.decision === 'approved' &&
        call.local_decision!.sticky &&
        call.device_id &&
        typeof command === 'string' &&
        command
        ? [{ callId: call.call_id, deviceId: call.device_id, command }]
        : [];
    });
    const sent = await dispatch(
      submitToolActions({ toolActions, index, autoApprove }),
    );
    const outcome: ToolActionsOutcome | 'failed' =
      submitToolActions.fulfilled.match(sent) ? sent.payload : 'failed';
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
      toolActions.some(
        (action) => callNow(action.call_id)?.status === 'awaiting_approval',
      );
    // Turned away before anything ran: let the user decide again.
    if (outcome === 'refused') {
      if (stillOpen()) clearDecisions();
      return;
    }
    if (outcome === 'ran' && !stillWaiting()) return;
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
      }),
    );
    if (!stillOpen()) return;
    // Taken after all, with no answer to say so on the way: only a call
    // the record shows run in this turn (not expired, moved on, missing or
    // still waiting) is auto-approved.
    const ran = (callId: string) => {
      const call = callNow(callId);
      return (
        !!call &&
        !call.not_run &&
        call.status !== 'awaiting_approval' &&
        call.status !== 'denied'
      );
    };
    const taken =
      outcome === 'ran' ? [] : autoApprove.filter((item) => ran(item.callId));
    if (stillWaiting()) clearDecisions();
    await registerAutoApprove(
      taken,
      (getState() as RootState).preference.token,
    );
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
    if (!turn || call?.local_decision?.sent) return;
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
    // A Connect card waits on an account, not a yes: it is left to the user.
    turn.waiting
      .filter((call) => !call.local_decision && !call.connection_required)
      .forEach((call) =>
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

/**
 * Resume a turn paused on clarifying questions (`ask_user`) with the user's
 * answers, or with Just answer. The cards fold into their record at once
 * (`answeredCall`); the resumed stream then writes the answer below them.
 */
export const resumeQuestion = createAsyncThunk<
  void,
  { callId: string; action: QuestionAction }
>('resumeQuestion', async ({ callId, action }, { dispatch, getState }) => {
  const { queries } = (getState() as RootState).conversation;
  const { index, call } = findQuestionCall(queries, callId);
  await resumeQuestionCall({
    turn: queries[index],
    call,
    action,
    updateQuery: (query) =>
      dispatch(conversationSlice.actions.updateQuery({ index, query })),
    updateToolCall: (toolCall) =>
      dispatch(
        conversationSlice.actions.updateToolCall({
          index,
          tool_call: toolCall,
        }),
      ),
    send: async () => {
      const sent = await dispatch(
        submitToolActions({
          toolActions: [{ call_id: callId, ...action }],
          index,
        }),
      );
      return submitToolActions.rejected.match(sent)
        ? !sent.meta.aborted
        : sent.payload !== 'ran';
    },
  });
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
  let messageId = state.conversation.queries[pausedIndex]?.messageId;
  await handleSubmitToolActions(
    conversationId,
    toolActions,
    state.preference.token,
    signal,
    (event) => {
      const data = JSON.parse(event.data);
      const targetIndex = pausedIndex;
      // The first frame tells whether the server took the request.
      if (outcome === null) {
        outcome =
          data.type !== 'error' || data.code === NOT_PENDING_CODE
            ? 'ran'
            : data.code === CONNECTION_LOST
              ? 'lost'
              : 'refused';
        // Taken: from here on the device runs these commands unasked.
        if (data.type !== 'error' && autoApprove?.length)
          void registerAutoApprove(autoApprove, state.preference.token);
      }

      const current = (getState() as RootState).conversation;
      if (
        current.conversationId !== conversationId ||
        current.queries[targetIndex]?.messageId !== messageId ||
        lastShownIndex(current.queries) !== targetIndex
      )
        return;

      if (data.type === 'end') {
        if (current.status === 'loading' && !signal.aborted) {
          if (data.outcome)
            dispatch(conversationSlice.actions.setStatus('idle'));
          else dispatch(conversationSlice.actions.answerCompleted());
        }
        // Through the shared refresh, so a generated title announced while
        // it runs gets a list read after it (see refreshConversationList).
        void refreshConversationList(getState, dispatch);
      } else if (data.type === 'id') {
        // conversation ID already set
      } else if (data.type === 'message_id') {
        messageId ??= data.message_id;
        // Re-stamp; continuation reuses the original placeholder.
        dispatch(
          conversationSlice.actions.updateMessageMeta({
            index: targetIndex,
            messageId: data.message_id,
            steeringSupported: false,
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
      } else if (data.type === 'tool_calls_pending') {
        dispatch(conversationSlice.actions.setStatus('awaiting_tool_actions'));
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
      } else if (data.type === 'error' && data.code === NOT_PENDING_CODE) {
        // The approval is over (another tab moved on, decided it, or it
        // expired); nothing ran. Show the turn as it ended, not a failure.
        dispatch(loadConversation({ id: conversationId, force: true }));
      } else if (
        data.type === 'error' &&
        data.code === CONNECTION_LOST &&
        data.message_id
      ) {
        // The server took the decision and may still finish the turn;
        // follow it by polling, as a lost chat stream does.
        dispatch(
          tailInFlightMessage({
            messageId: data.message_id,
            index: targetIndex,
            conversationId,
          }),
        );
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
  return outcome ?? 'ran';
}

export const conversationSlice = createSlice({
  name: 'conversation',
  initialState,
  reducers: {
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
      // Whether the failed answer kept its output belonged to that attempt.
      delete state.queries[index].retainedOutput;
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
      action: PayloadAction<{
        query: Partial<Query>;
        adoptDraftQueue?: boolean;
      }>,
    ) {
      const nextId = action.payload.query.conversationId ?? null;
      // Keep queued messages in their original chat when the user switches.
      // A fresh chat adopts its draft queue only when the server assigns its
      // id during that same running answer.
      if (nextId !== state.conversationId) {
        state.conversationName = null;
        // A ready queue is retained: loadConversation reconciles it against
        // the loaded chat's terminal outcome, so an answer that finished
        // while the user was elsewhere still starts its queue on return. It
        // cannot drain in another chat (the drain checks the scope). A stop
        // pressed for one chat is keyed by scope and holds across the switch.
        if (
          action.payload.adoptDraftQueue &&
          state.conversationId === null &&
          nextId
        ) {
          const oldScope = state.queueScope;
          state.queuedMessages.forEach((message) => {
            if (message.scope === oldScope) message.scope = nextId;
          });
          if (oldScope !== undefined) {
            const stopIndex = state.stopRequestedScopes.indexOf(oldScope);
            if (stopIndex !== -1) state.stopRequestedScopes[stopIndex] = nextId;
          }
        }
        state.queueScope = nextId ?? `draft:${newIdempotencyKey()}`;
        state.steering = [];
      }
      state.conversationId = nextId;
      state.status = 'idle';
    },
    // Sets id without touching status; used mid-stream where the
    // status-flipping updateConversationId would drop later chunks.
    setConversationId(state, action: PayloadAction<string | null>) {
      if (action.payload !== state.conversationId)
        state.conversationName = null;
      if (state.conversationId === null && action.payload) {
        const oldScope = state.queueScope;
        state.queuedMessages.forEach((message) => {
          if (message.scope === oldScope) message.scope = action.payload!;
        });
        if (oldScope !== undefined) {
          const stopIndex = state.stopRequestedScopes.indexOf(oldScope);
          if (stopIndex !== -1)
            state.stopRequestedScopes[stopIndex] = action.payload!;
        }
        state.queueScope = action.payload;
      }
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
        state.queries[index].tool_calls[existingIndex] = {
          ...existingCall,
          ...tool_call,
        };
      } else state.queries[index].tool_calls.push(tool_call);

      if (!state.queries[index].segments) state.queries[index].segments = [];
      recordToolCall(state.queries[index].segments, tool_call.call_id);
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
      state.queueReadyScope = undefined;
      if (action.payload === 'awaiting_tool_actions') {
        const activeQuery = state.queries.at(-1);
        if (activeQuery?.steeringSupported)
          activeQuery.steeringSupported = false;
      }
      // A stop is keyed to its own chat's scope, so loading or tailing a
      // turn (even that chat's) neither drops it nor blocks another chat.
      if (
        action.payload === 'idle' ||
        action.payload === 'failed' ||
        action.payload === 'awaiting_tool_actions'
      ) {
        state.steering.forEach((note) => {
          if (!note.applied && !note.outcome) note.outcome = 'unconfirmed';
        });
      }
    },
    /**
     * The running answer completed successfully: the chat is idle again, and
     * unapplied steering remains available as a follow-up. This completion
     * starts the queued follow-ups.
     */
    answerCompleted(state) {
      state.status = 'idle';
      // A stop the user pressed wins even if the answer finished before the
      // server took it: its queued prompt waits for an explicit "Send now".
      // A stop belongs to its own chat, so another chat's clean completion
      // still advances that chat's queue.
      if (
        state.queueScope &&
        !state.stopRequestedScopes.includes(state.queueScope)
      )
        state.queueReadyScope = state.queueScope;
      state.steering.forEach((note) => {
        if (!note.applied && !note.outcome) note.outcome = 'unconfirmed';
      });
    },
    /** The user pressed Stop for the running turn, before the server took it. */
    requestStop(state) {
      // Each chat holds its own queue: stopping a second chat must not
      // release the first one's hold.
      const scope = state.queueScope;
      if (scope && !state.stopRequestedScopes.includes(scope))
        state.stopRequestedScopes.push(scope);
    },
    /**
     * A loaded chat's last answer is confirmed complete: its queued follow-up
     * may start, as it would have when that answer's stream ended.
     */
    queueReady(state, action: PayloadAction<string>) {
      const scope = action.payload;
      if (!state.queuedMessages.some((message) => message.scope === scope))
        return;
      // A chat whose running turn the user stopped waits for them to start
      // its next turn explicitly; the stop of another chat does not apply.
      if (state.stopRequestedScopes.includes(scope)) return;
      state.status = 'idle';
      state.queueReadyScope = scope;
      state.steering.forEach((note) => {
        if (!note.applied && !note.outcome) note.outcome = 'unconfirmed';
      });
    },
    /** Hold a message to start once the running answer ends (oldest first). */
    queueMessage(
      state,
      action: PayloadAction<{
        text: string;
        id?: string;
        /** The files bound to this text; the composer's are left alone. */
        attachments?: { id: string; fileName: string }[];
        fromSteering?: boolean;
      }>,
    ) {
      const text = action.payload.text.trim();
      if (!text) return;
      const scope = state.queueScope ?? `draft:${newIdempotencyKey()}`;
      state.queueScope = scope;
      state.queuedMessages.push({
        id: action.payload.id ?? newIdempotencyKey(),
        text,
        scope,
        ...(action.payload.fromSteering && { fromSteering: true }),
        ...(action.payload.attachments?.length
          ? { attachments: action.payload.attachments }
          : {}),
      });
    },
    queueUnappliedSteering(state, action: PayloadAction<string>) {
      const note = state.steering.find(({ id }) => id === action.payload);
      if (!note?.text || note.applied || note.outcome !== 'not_applied') return;
      conversationSlice.caseReducers.queueMessage(state, {
        type: 'conversation/queueMessage',
        payload: { text: note.text, fromSteering: true },
      });
      state.steering = state.steering.filter(({ id }) => id !== note.id);
      const consumed = (state.consumedSteeringIds ??= {});
      (consumed[state.queueScope ?? ''] ??= []).push(
        steeringOutcomeKey(note.messageId, note.id),
      );
    },
    restoreSteeringPromotions(
      state,
      action: PayloadAction<{ scope: string; promotions: SteeringPromotions }>,
    ) {
      const { scope, promotions } = action.payload;
      const consumed = (state.consumedSteeringIds ??= {});
      if (consumed[scope]) return;
      consumed[scope] = promotions.consumed;
      state.queuedMessages.push(...promotions.queued);
    },
    beginQueuedSend(state, action: PayloadAction<QueuedMessage>) {
      const item = action.payload;
      if (item.fromSteering) {
        (state.sendingSteeringFollowUps ??= []).push({
          ...item,
          uncertain: true,
        });
      }
      conversationSlice.caseReducers.removeQueuedMessage(state, {
        type: 'conversation/removeQueuedMessage',
        payload: item.id,
      });
    },
    finishSteeringFollowUp(state, action: PayloadAction<string>) {
      state.sendingSteeringFollowUps = state.sendingSteeringFollowUps?.filter(
        ({ id }) => id !== action.payload,
      );
    },
    updateQueuedMessage(
      state,
      action: PayloadAction<{ id: string; text: string }>,
    ) {
      const queued = state.queuedMessages.find(
        (message) => message.id === action.payload.id,
      );
      const text = action.payload.text.trim();
      if (!queued || !text) return;
      queued.text = text;
    },
    removeQueuedMessage(state, action: PayloadAction<string>) {
      state.queuedMessages = state.queuedMessages.filter(
        (message) => message.id !== action.payload,
      );
    },
    setQueuedMessageEditing(
      state,
      action: PayloadAction<{ id: string; editing: boolean }>,
    ) {
      const item = state.queuedMessages.find(
        ({ id }) => id === action.payload.id,
      );
      if (item) item.editing = action.payload.editing;
    },
    /**
     * Roll back the optimistic row and retain the idempotent queue entry.
     *
     * ``before``/``after`` are the ids of the queued messages around it when
     * it was sent: it goes back beside whichever of them still waits, so
     * messages removed from the queue meanwhile do not reorder what remains.
     */
    rollbackQueuedSend(
      state,
      action: PayloadAction<{
        item: QueuedMessage;
        before?: string;
        after?: string;
      }>,
    ) {
      const { item: queuedItem, before, after } = action.payload;
      const item = { ...queuedItem };
      if (state.queueScope === item.scope) {
        const row = state.queries.find(
          (query) => query.idempotencyKey === item.id,
        );
        if (row?.messageId) return;
        item.error = row?.error ?? item.error;
        item.errorCode = row?.errorCode ?? item.errorCode;
        state.queries = state.queries.filter(
          (query) => query.idempotencyKey !== item.id,
        );
      }
      state.queuedMessages = state.queuedMessages.filter(
        (message) => message.id !== item.id,
      );
      // Back in its place relative to what remains: before the item that
      // followed it, else after the one that preceded it, else last.
      const afterAt =
        after === undefined
          ? -1
          : state.queuedMessages.findIndex((message) => message.id === after);
      const beforeAt =
        afterAt !== -1 || before === undefined
          ? -1
          : state.queuedMessages.findIndex((message) => message.id === before);
      const insertAt =
        afterAt !== -1
          ? afterAt
          : beforeAt !== -1
            ? beforeAt + 1
            : state.queuedMessages.length;
      state.queuedMessages.splice(insertAt, 0, item);
    },
    /** Record an instruction sent to the running answer. */
    addSteeringNote(
      state,
      action: PayloadAction<{
        id: string;
        text: string;
        messageId?: string;
        unconfirmed?: boolean;
        retryable?: boolean;
      }>,
    ) {
      const text = action.payload.text.trim();
      if (
        !text ||
        state.consumedSteeringIds?.[state.queueScope ?? '']?.includes(
          steeringOutcomeKey(action.payload.messageId, action.payload.id),
        )
      )
        return;
      // A steering acknowledgement may have arrived first (via SSE): keep
      // that note and its applied state instead of adding a duplicate
      // waiting one.
      const existing = state.steering.find(
        (note) => note.id === action.payload.id,
      );
      if (existing) {
        if (!existing.text) existing.text = text;
        existing.messageId ??= action.payload.messageId;
        existing.retryable = action.payload.retryable;
        if (!action.payload.unconfirmed && existing.outcome === 'unconfirmed')
          delete existing.outcome;
        return;
      }
      state.steering.push({
        id: action.payload.id,
        text,
        ...(action.payload.messageId && {
          messageId: action.payload.messageId,
        }),
        applied: false,
        ...(action.payload.unconfirmed && { outcome: 'unconfirmed' }),
        retryable: action.payload.retryable,
      });
    },
    settleSteeringRetry(state, action: PayloadAction<string>) {
      const note = state.steering.find(({ id }) => id === action.payload);
      if (note) delete note.retryable;
    },
    /** The run read a steering instruction: mark it delivered. */
    markSteeringApplied(
      state,
      action: PayloadAction<string | { id?: string | null; text?: string }>,
    ) {
      const payload = action.payload;
      const id =
        typeof payload === 'string' ? undefined : (payload.id ?? undefined);
      const text = (
        typeof payload === 'string' ? payload : (payload.text ?? '')
      ).trim();
      if (id) {
        const existing = state.steering.find((note) => note.id === id);
        if (existing) {
          if (text) existing.text = text;
          existing.applied = true;
          delete existing.outcome;
          return;
        }
        // Acknowledgement arrived before the submission's note: record it as
        // already delivered, once, and only while an answer is running.
        if (state.status !== 'loading') return;
        if (state.steering.some((note) => note.id === id)) return;
        state.steering.push({
          id,
          text: text || '',
          applied: true,
        });
        return;
      }
      if (!text) return;
      const waiting = state.steering.find(
        (note) => !note.applied && note.text === text,
      );
      if (waiting) {
        waiting.applied = true;
        delete waiting.outcome;
        return;
      }
      // Sent from another tab or device: show it as delivered here too. Only
      // for an answer still being written, and never twice for a replay.
      if (
        state.status !== 'loading' ||
        state.steering.some((note) => note.applied && note.text === text)
      )
        return;
      state.steering.push({
        id: newIdempotencyKey(),
        text,
        applied: true,
      });
    },
    markSteeringNotApplied(
      state,
      action: PayloadAction<{ id?: string | null; text?: string }>,
    ) {
      const id = action.payload.id;
      const text = (action.payload.text ?? '').trim();
      const existing = state.steering.find((note) =>
        id ? note.id === id : !note.applied && note.text === text,
      );
      if (existing) {
        if (text) existing.text = text;
        existing.outcome = 'not_applied';
      } else if ((id || text) && state.status === 'loading') {
        state.steering.push({
          id: id ?? newIdempotencyKey(),
          text,
          applied: false,
          outcome: 'not_applied',
        });
      }
    },
    applySteeringOutcomes(
      state,
      action: PayloadAction<{
        messageId?: string;
        outcomes?: unknown;
        superseded?: boolean;
      }>,
    ) {
      const { messageId, outcomes, superseded } = action.payload;
      if (!Array.isArray(outcomes)) return;
      for (const event of outcomes) {
        if (event?.type !== 'steering') continue;
        const text =
          typeof event.instruction === 'string' ? event.instruction.trim() : '';
        const rawId = event.steering_id ?? event.id;
        const id =
          typeof rawId === 'string' && rawId
            ? rawId
            : text && JSON.stringify([messageId, text]);
        if (
          !id ||
          state.consumedSteeringIds?.[state.queueScope ?? '']?.includes(
            steeringOutcomeKey(messageId, id),
          )
        )
          continue;
        const existing = state.steering.find((note) => note.id === id);
        const applied = event.status !== 'not_applied';
        if (existing) {
          if (text) existing.text = text;
          existing.messageId ??= messageId;
          existing.applied = applied;
          existing.retryable = false;
          if (applied) delete existing.outcome;
          else existing.outcome = 'not_applied';
        } else if (!superseded || !applied) {
          state.steering.push({
            id,
            text,
            ...(messageId && { messageId }),
            applied,
            ...(!applied && { outcome: 'not_applied' as const }),
          });
        }
      }
    },
    updateMessageMeta(
      state,
      action: PayloadAction<{
        index: number;
        messageId?: string;
        steeringSupported?: boolean;
        requestId?: string;
        /** The saved row's ``timestamp``; a resumed turn's stream has none. */
        timestamp?: string;
      }>,
    ) {
      const { index, messageId, steeringSupported, requestId, timestamp } =
        action.payload;
      const query = state.queries[index];
      if (!query) return;
      if (messageId) query.messageId = messageId;
      if (steeringSupported !== undefined)
        query.steeringSupported = steeringSupported;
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
      conversationSlice.caseReducers.applySteeringOutcomes(state, {
        type: 'conversation/applySteeringOutcomes',
        payload: {
          messageId: query.messageId,
          outcomes: tail?.steering_outcomes,
        },
      });
      // A tail carries the order the server rebuilt from its journal when
      // it has one; otherwise the live order is left alone: dropping it here
      // left the stream reducers rebuilding a partial one from the next
      // delta, which hid every step that came before. It is rendering that
      // decides, per answer, whether the recorded order still accounts for
      // the snapshot or synthesis has to take over.
      const status = tail?.status as MessageStatus | undefined;
      query.messageStatus = status;
      query.steeringSupported = tail?.steering_supported === true;
      query.lastHeartbeatAt = tail?.last_heartbeat_at ?? query.lastHeartbeatAt;
      if (status === 'failed') {
        // Surface as error so the placeholder text never renders.
        const stored = readStoredError(
          tail?.error,
          tail?.error_code,
          tail?.error_params,
        );
        query.error = stored.message;
        setErrorDetail(query, stored.code, stored.params);
        if (stored.code !== 'time_limit' && tail?.outcome !== 'failed') {
          delete query.response;
          return;
        }
        // A failed continuation kept the output it produced: mark the row so
        // its answer renders beside the error, as hydration does.
        if (tail?.outcome === 'failed') query.retainedOutput = true;
        // A failed time-limit tail still carries the saved answer's details.
        // Apply them below, preserving already streamed text if it is absent.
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
      if (Array.isArray(tail?.tool_calls) && tail.tool_calls.length > 0) {
        query.tool_calls = tail.tool_calls;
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
      state.queueScope = `draft:${newIdempotencyKey()}`;
      // A stopped chat whose queued follow-up survives the reset keeps its
      // hold, so reopening it does not send that follow-up on its own. A
      // stopped draft with nothing queued has nothing left to hold.
      const held = new Set(
        state.queuedMessages.map((message) => message.scope),
      );
      state.stopRequestedScopes = state.stopRequestedScopes.filter((scope) =>
        held.has(scope),
      );
      state.steering = [];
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
      .addCase(fetchAnswer.pending, (state, action) => {
        state.queueReadyScope = undefined;
        // An explicit send starts this chat's next turn, releasing the hold
        // a Stop left on its previous one. Another chat's hold is untouched.
        state.stopRequestedScopes = state.stopRequestedScopes.filter(
          (scope) => scope !== state.queueScope,
        );
        state.status = 'loading';
        // An automatic follow-up can start as soon as a turn ends. Keep its
        // unapplied instructions available for Ask Next in the same chat.
        state.steering = state.steering
          .filter(
            (note) =>
              note.text &&
              (note.outcome === 'not_applied' ||
                (action.meta.arg.indx !== undefined &&
                  note.messageId &&
                  !note.applied)),
          )
          .map((note) => ({
            ...note,
            outcome: note.outcome ?? 'unconfirmed',
            retryable: false,
          }));
        // Sending a new message moves past a turn still waiting on an
        // approval: the server records those calls as never run, and so does
        // this view, so the card can't be approved after the fact.
        state.queries.forEach((query) => {
          query.tool_calls?.forEach((call) => {
            if (isWaitingOnUser([call])) {
              call.status = 'denied';
              call.not_run = 'moved_on';
            }
          });
        });
      })
      .addCase(fetchAnswer.rejected, (state, action) => {
        if (
          action.meta.arg.queueScope &&
          action.meta.arg.queueScope !== state.queueScope
        )
          return;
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

const NO_QUEUE: QueuedMessage[] = [];
const NO_STEERING: SteeringNote[] = [];

export const selectQueuedMessages = createSelector(
  [
    (state: RootState) => state.conversation.queuedMessages ?? NO_QUEUE,
    (state: RootState) =>
      state.conversation.queueScope ?? state.conversation.conversationId,
  ],
  (messages, scope) => messages.filter((message) => message.scope === scope),
);

export const selectSteeringNotes = (state: RootState) =>
  state.conversation.steering ?? NO_STEERING;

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
  addQuery,
  updateQuery,
  resendQuery,
  updateStreamingQuery,
  updateConversationId,
  updateThought,
  updateStreamingSource,
  updateToolCall,
  setToolDecision,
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
  answerCompleted,
  setQueuedMessageEditing,
  queueMessage,
  queueUnappliedSteering,
  updateQueuedMessage,
  removeQueuedMessage,
  addSteeringNote,
  markSteeringApplied,
  markSteeringNotApplied,
} = conversationSlice.actions;
export default conversationSlice.reducer;

// Listener (not a reducer) so a scheduled message appended to the open
// chat can dispatch loadConversation + sidebar refresh.
/** How long a continuation that landed mid-stream waits for the stream to end. */
export const CONTINUATION_REFRESH_WAIT_MS = 10 * 60 * 1000;

export const conversationListenerMiddleware = createListenerMiddleware();

// Persist only explicit steering promotions. A reload during a send restores
// its original submission key and requires an explicit retry.
conversationListenerMiddleware.startListening({
  predicate: (_action, current, previous) => {
    const after = (current as RootState).conversation;
    const before = (previous as RootState).conversation;
    return (
      after.consumedSteeringIds !== before.consumedSteeringIds ||
      after.queuedMessages !== before.queuedMessages ||
      after.sendingSteeringFollowUps !== before.sendingSteeringFollowUps
    );
  },
  effect: (_action, { getState }) => {
    const state = (getState() as RootState).conversation;
    for (const [scope, consumed] of Object.entries(
      state.consumedSteeringIds ?? {},
    )) {
      if (scope.startsWith('draft:')) continue;
      const queued = state.queuedMessages
        .filter((item) => item.fromSteering && item.scope === scope)
        .map((item) => ({ ...item, editing: false }));
      const sending = (state.sendingSteeringFollowUps ?? []).filter(
        (item) =>
          item.scope === scope && !queued.some(({ id }) => id === item.id),
      );
      try {
        sessionStorage.setItem(
          steeringPromotionsKey(scope),
          JSON.stringify({ consumed, queued: [...queued, ...sending] }),
        );
      } catch {
        // Storage can be disabled or full. The active chat still owns its queue.
      }
    }
  },
});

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

// A turn this chat shows waiting on an approval was moved past in another tab
// (or the request expired): reload it so the card becomes the call that never
// ran. Never mid-stream: a reload then would drop the stream's later chunks,
// so it waits for the stream (or a tail that may still hold the old turn) to end.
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
    listenerApi.dispatch(loadConversation({ id: conversationId, force: true }));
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

/**
 * "Ask next": when an answer ends successfully, start the first queued
 * follow-up through the normal send path, one at a time. Nothing queued
 * leaves the chat alone, and a stop or a failure keeps the queue as it was.
 */
const queuedDrains = new Set<string>();

conversationListenerMiddleware.startListening({
  matcher: isAnyOf(
    conversationSlice.actions.answerCompleted,
    conversationSlice.actions.queueReady,
    queueUnappliedSteering,
    conversationSlice.actions.setQueuedMessageEditing,
    conversationSlice.actions.removeQueuedMessage,
  ),
  effect: (_action, listenerApi) => {
    const completed = (listenerApi.getState() as RootState).conversation;
    const scope = completed.queueReadyScope;
    if (!scope) return;
    // A reconnect can replay ``end``: one delivery owns the queue.
    if (queuedDrains.has(scope)) return;
    queuedDrains.add(scope);
    // The stream that just ended still holds the abort slot; let it close
    // before the next request takes its place.
    setTimeout(() => {
      queuedDrains.delete(scope);
      const state = listenerApi.getState() as RootState;
      const next = (state.conversation.queuedMessages ?? []).find(
        (message) => message.scope === scope,
      );
      // Only from an idle chat: a follow-up of a follow-up waits its turn.
      if (
        !next ||
        next.editing ||
        // Its earlier send may have landed; only the user resends it.
        next.uncertain ||
        state.conversation.queueReadyScope !== scope ||
        state.conversation.queueScope !== scope ||
        state.conversation.status !== 'idle'
      )
        return;
      void listenerApi.dispatch(sendQueuedMessage({ id: next.id, scope }));
    }, 0);
  },
});
