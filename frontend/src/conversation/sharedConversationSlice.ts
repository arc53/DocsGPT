import { envVar } from '@/env';
import { createSlice } from '@reduxjs/toolkit';
import type { PayloadAction } from '@reduxjs/toolkit';
import store from '../store';
import { ApiError } from '../api/services/apiError';
import { readChatRequest } from '../personRequests/chatRequest';
import { isUuid } from '../utils/wireGuards';
import { hydrateSegments } from './answerSegments';
import { Query, Status, Answer } from '../conversation/conversationModels';
import {
  type ErrorParams,
  readStreamError,
  setErrorDetail,
} from './curatedError';
import { createAsyncThunk } from '@reduxjs/toolkit';
import {
  handleFetchSharedAnswer,
  handleFetchSharedAnswerStreaming,
} from './conversationHandlers';
import {
  selectSendableAttachmentIds,
  clearAttachments,
} from '../upload/uploadSlice';

const API_STREAMING = envVar('VITE_API_STREAMING') === 'true';
interface SharedConversationsType {
  queries: Query[];
  apiKey?: string;
  identifier: string;
  /**
   * The conversation this visit's questions go to, from its first answer. In
   * memory only: a reload or another tab is another visit.
   */
  conversationId: string | null;
  /** The question being answered; a late event of an older one is dropped. */
  requestId: string | null;
  status: Status;
  date?: string;
  title?: string;
}

const initialState: SharedConversationsType = {
  queries: [],
  identifier: '',
  conversationId: null,
  requestId: null,
  status: 'idle',
};

export const fetchSharedAnswer = createAsyncThunk<Answer, { question: string }>(
  'shared/fetchAnswer',
  async ({ question }, { dispatch, getState, signal, requestId }) => {
    const state = getState() as RootState;
    // Opening another share leaves this one's answer streaming: what still
    // arrives must not land in the chat, or the visit, now on screen.
    const superseded = () =>
      (getState() as RootState).sharedConversation.requestId !== requestId;

    const attachmentIds = selectSendableAttachmentIds(state);

    if (attachmentIds.length > 0) {
      dispatch(clearAttachments());
    }

    if (state.preference && state.sharedConversation.apiKey) {
      if (API_STREAMING) {
        await handleFetchSharedAnswerStreaming(
          question,
          signal,
          state.sharedConversation.apiKey,
          state.sharedConversation.identifier,
          state.sharedConversation.conversationId,
          attachmentIds,
          (event) => {
            if (superseded()) return;
            const data = JSON.parse(event.data);
            // check if the 'end' event has been received
            if (data.type === 'end') {
              // set status to 'idle'
              dispatch(sharedConversationSlice.actions.setStatus('idle'));
            } else if (data.type === 'id' || data.type === 'message_id') {
              // `message_id` opens the stream, so a turn that fails or drops
              // before its `id` still belongs to the visit.
              dispatch(
                setConversationId(
                  data.type === 'id' ? data.id : data.conversation_id,
                ),
              );
            } else if (data.type === 'thought') {
              const result = data.thought;
              console.log('thought', result);
              dispatch(
                updateThought({
                  index: state.sharedConversation.queries.length - 1,
                  query: { thought: result },
                }),
              );
            } else if (data.type === 'source') {
              dispatch(
                updateStreamingSource({
                  index: state.sharedConversation.queries.length - 1,
                  query: { sources: data.source ?? [] },
                }),
              );
            } else if (data.type === 'tool_calls') {
              dispatch(
                updateToolCalls({
                  index: state.sharedConversation.queries.length - 1,
                  query: { tool_calls: data.tool_calls },
                }),
              );
            } else if (data.type === 'person_request') {
              // A workflow stopped to ask a person: the reader learns it waits.
              const personRequest = readChatRequest(data.request);
              if (personRequest)
                dispatch(
                  updateQuery({
                    index: state.sharedConversation.queries.length - 1,
                    query: { personRequest },
                  }),
                );
            } else if (data.type === 'guardrail') {
              // Shared conversations stream through the same route and so hit
              // the same output guard. Without this the event fell into the
              // final `else` and was read as an answer chunk.
              if (data.retract) {
                dispatch(
                  sharedConversationSlice.actions.retractResponse({
                    index: state.sharedConversation.queries.length - 1,
                  }),
                );
              }
            } else if (data.type === 'error') {
              // set status to 'failed'
              dispatch(sharedConversationSlice.actions.setStatus('failed'));
              dispatch(
                sharedConversationSlice.actions.raiseError({
                  index: state.sharedConversation.queries.length - 1,
                  ...readStreamError(data),
                }),
              );
            } else {
              const result = data.answer;
              dispatch(
                updateStreamingQuery({
                  index: state.sharedConversation.queries.length - 1,
                  query: { response: result },
                }),
              );
            }
          },
        );
      } else {
        const answer = await handleFetchSharedAnswer(
          question,
          signal,
          state.sharedConversation.apiKey,
          state.sharedConversation.identifier,
          state.sharedConversation.conversationId,
          attachmentIds,
        ).catch((error: unknown) => {
          if (!(error instanceof ApiError)) throw error;
          if (superseded()) return null;
          dispatch(sharedConversationSlice.actions.setStatus('failed'));
          dispatch(
            sharedConversationSlice.actions.raiseError({
              index: state.sharedConversation.queries.length - 1,
              ...readStreamError(error.body ?? {}),
            }),
          );
          return null;
        });
        if (answer && !superseded()) {
          dispatch(setConversationId(answer.conversationId));
          // A title is a name, not a path: shown whole (`API / Authentication`).
          const sourcesPrepped = answer.sources;

          dispatch(
            updateQuery({
              index: state.sharedConversation.queries.length - 1,
              query: { response: answer.answer, sources: sourcesPrepped },
            }),
          );
          dispatch(sharedConversationSlice.actions.setStatus('idle'));
        }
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
  },
);

export const sharedConversationSlice = createSlice({
  name: 'sharedConversation',
  initialState,
  reducers: {
    setStatus(state, action: PayloadAction<Status>) {
      state.status = action.payload;
    },
    setIdentifier(state, action: PayloadAction<string>) {
      state.identifier = action.payload;
    },
    setConversationId(state, action: PayloadAction<string | null>) {
      // The server names an answer it could not store "None".
      if (isUuid(action.payload)) state.conversationId = action.payload;
    },
    // Opening another share starts empty, not on the last one's chat.
    resetSharedConversation() {
      return initialState;
    },
    setFetchedData(
      state,
      action: PayloadAction<{
        queries: Query[];
        title: string;
        date: string;
        identifier: string;
      }>,
    ) {
      const { queries, title, identifier, date } = action.payload;
      // A share carries the saved order as lengths; the bubble needs the text.
      state.queries = queries.map((query) => {
        const {
          person_request: stored,
          slider_values: sliderValues,
          ...rest
        } = query as Query & {
          person_request?: unknown;
          slider_values?: Query['sliderValues'];
        };
        const personRequest = readChatRequest(stored);
        return {
          ...rest,
          ...(sliderValues ? { sliderValues } : {}),
          segments: hydrateSegments(
            query.segments,
            query.response,
            query.thought,
          ),
          // Names to show: nothing of the owner's files goes with a question.
          ...(query.attachments
            ? {
                attachments: query.attachments.map(({ fileName }) => ({
                  fileName,
                })),
              }
            : {}),
          // Only that the turn waits (or no longer does) for a person.
          ...(personRequest ? { personRequest } : {}),
        };
      });
      state.title = title;
      state.date = date;
      state.identifier = identifier;
    },
    setClientApiKey(state, action: PayloadAction<string>) {
      state.apiKey = action.payload;
    },
    addQuery(state, action: PayloadAction<Query>) {
      state.queries.push(action.payload);
    },
    updateStreamingQuery(
      state,
      action: PayloadAction<{ index: number; query: Partial<Query> }>,
    ) {
      const { index, query } = action.payload;
      if (query.response !== undefined) {
        state.queries[index].response =
          (state.queries[index].response || '') + query.response;
      }
    },
    updateToolCalls(
      state,
      action: PayloadAction<{ index: number; query: Partial<Query> }>,
    ) {
      const { index, query } = action.payload;
      if (!state.queries[index].tool_calls) {
        state.queries[index].tool_calls = query?.tool_calls;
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
    updateThought(
      state,
      action: PayloadAction<{ index: number; query: Partial<Query> }>,
    ) {
      const { index, query } = action.payload;
      if (query.thought != undefined) {
        state.queries[index].thought =
          (state.queries[index].thought || '') + query.thought;
      } else {
        state.queries[index] = {
          ...state.queries[index],
          ...query,
        };
      }
    },
    updateStreamingSource(
      state,
      action: PayloadAction<{ index: number; query: Partial<Query> }>,
    ) {
      const { index, query } = action.payload;
      if (!state.queries[index].sources) {
        state.queries[index].sources = query.sources ?? [];
      } else if (query.sources && query.sources.length > 0) {
        state.queries[index].sources = [
          ...(state.queries[index].sources ?? []),
          ...query.sources,
        ];
      }
    },
    raiseError(
      state,
      action: PayloadAction<{
        index: number;
        message: string;
        /** Why the turn failed (``context_length_exceeded``), when known. */
        code?: string;
        /** The values a curated error was worded from. */
        params?: ErrorParams;
      }>,
    ) {
      const { index, message, code, params } = action.payload;
      state.queries[index].error = message;
      setErrorDetail(state.queries[index], code, params);
    },
    retractResponse(state, action: PayloadAction<{ index: number }>) {
      // A guardrail tripped after tokens were already rendered. The backend
      // has replaced the persisted message with the block message, so drop the
      // partial answer here too — otherwise the leaked text stays on screen
      // until reload and contradicts what is in the database.
      const { index } = action.payload;
      if (!state.queries[index]) return;
      state.queries[index].response = '';
      state.queries[index].thought = '';
    },
  },
  extraReducers(builder) {
    builder
      .addCase(fetchSharedAnswer.pending, (state, action) => {
        state.status = 'loading';
        state.requestId = action.meta.requestId;
        // The question asked is the last one. A retry starts its answer over:
        // an error left on it would hide the new answer.
        const asked = state.queries.at(-1);
        if (asked)
          state.queries[state.queries.length - 1] = {
            prompt: asked.prompt,
            attachments: asked.attachments,
          };
      })
      .addCase(fetchSharedAnswer.rejected, (state, action) => {
        if (state.requestId !== action.meta.requestId) return;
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

export const {
  setStatus,
  setIdentifier,
  setConversationId,
  resetSharedConversation,
  setFetchedData,
  setClientApiKey,
  raiseError,
  updateQuery,
  updateStreamingQuery,
  updateThought,
  updateToolCalls,
  addQuery,
  updateStreamingSource,
  retractResponse,
} = sharedConversationSlice.actions;

export const selectStatus = (state: RootState) =>
  state.sharedConversation.status;
export const selectClientAPIKey = (state: RootState) =>
  state.sharedConversation.apiKey;
export const selectQueries = (state: RootState) =>
  state.sharedConversation.queries;
export const selectTitle = (state: RootState) => state.sharedConversation.title;
export const selectDate = (state: RootState) => state.sharedConversation.date;

type RootState = ReturnType<typeof store.getState>;

export default sharedConversationSlice.reducer;
