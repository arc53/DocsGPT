import { envVar } from '@/env';
import { createSlice } from '@reduxjs/toolkit';
import type { PayloadAction } from '@reduxjs/toolkit';
import store from '../store';
import { readChatRequest } from '../personRequests/chatRequest';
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
  status: Status;
  date?: string;
  title?: string;
}

const initialState: SharedConversationsType = {
  queries: [],
  identifier: '',
  status: 'idle',
};

export const fetchSharedAnswer = createAsyncThunk<Answer, { question: string }>(
  'shared/fetchAnswer',
  async ({ question }, { dispatch, getState, signal }) => {
    const state = getState() as RootState;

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
          state.sharedConversation.queries,
          attachmentIds,
          (event) => {
            const data = JSON.parse(event.data);
            // check if the 'end' event has been received
            if (data.type === 'end') {
              // set status to 'idle'
              dispatch(sharedConversationSlice.actions.setStatus('idle'));
              dispatch(saveToLocalStorage());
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
          attachmentIds,
        );
        if (answer) {
          const sourcesPrepped = answer.sources.map(
            (source: { title: string }) => {
              if (source && source.title) {
                const titleParts = source.title.split('/');
                return {
                  ...source,
                  title: titleParts[titleParts.length - 1],
                };
              }
              return source;
            },
          );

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
      const previousQueriesStr = localStorage.getItem(identifier);
      const localySavedQueries: Query[] = previousQueriesStr
        ? JSON.parse(previousQueriesStr)
        : [];
      // A share carries the saved order as lengths; the bubble needs the text.
      const fetched = queries.map((query) => {
        const { person_request: stored, ...rest } = query as Query & {
          person_request?: unknown;
        };
        const personRequest = readChatRequest(stored);
        return {
          ...rest,
          segments: hydrateSegments(
            query.segments,
            query.response,
            query.thought,
          ),
          // Only that the turn waits (or no longer does) for a person.
          ...(personRequest ? { personRequest } : {}),
        };
      });
      state.queries = [...fetched, ...localySavedQueries];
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
    saveToLocalStorage(state) {
      const previousQueriesStr = localStorage.getItem(state.identifier);
      previousQueriesStr
        ? localStorage.setItem(
            state.identifier,
            JSON.stringify([
              ...JSON.parse(previousQueriesStr),
              state.queries[state.queries.length - 1],
            ]),
          )
        : localStorage.setItem(
            state.identifier,
            JSON.stringify([state.queries[state.queries.length - 1]]),
          );
    },
  },
  extraReducers(builder) {
    builder
      .addCase(fetchSharedAnswer.pending, (state) => {
        state.status = 'loading';
      })
      .addCase(fetchSharedAnswer.rejected, (state, action) => {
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
  resetSharedConversation,
  setFetchedData,
  setClientApiKey,
  raiseError,
  updateQuery,
  updateStreamingQuery,
  updateThought,
  updateToolCalls,
  addQuery,
  saveToLocalStorage,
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
