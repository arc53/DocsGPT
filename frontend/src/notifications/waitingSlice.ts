import {
  createAsyncThunk,
  createListenerMiddleware,
  createSelector,
  createSlice,
  type PayloadAction,
} from '@reduxjs/toolkit';

import activityService from '../api/services/activityService';
import { isFreshEvent } from '../backgroundJobs/backgroundListener';
import { isWaitingNotice } from '../backgroundJobs/kinds';
import {
  REQUEST_EVENTS,
  type RequestEventPayload,
} from '../personRequests/types';
import {
  loadDismissed,
  saveDismissed,
  type DismissedEntry,
} from './dismissedPersistence';
import {
  loadWorkspaces,
  type WorkspaceRow,
  type WorkspaceState,
} from '../workspace/workspaceSlice';
import { sseEventReceived, type SSEEvent } from './notificationsSlice';
import type {
  NeedsYouCounts,
  WaitingItem,
  WaitingList,
  WaitingRequest,
} from './waitingTypes';

const DISMISSED_STORAGE_KEY = 'docsgpt:dismissedWaiting';
const DISMISSED_CAP = 200;
// Longer than any chat pause (30 min); a request closed on the toast shows
// again a day later, on Activity › Now all along.
const DISMISSED_TTL_MS = 24 * 60 * 60 * 1000;

/** Refetches wait this long, so a burst of events costs one request each. */
export const WAITING_REFRESH_MS = 800;

/**
 * What waits for the person in every workspace: the "Waiting for you"
 * toast's rows and the workspace switcher's counts.
 *
 * The server's list (`GET /api/activity/waiting_for_you`) is the truth: it
 * loads at start, so the rows survive a reload whatever the event backlog
 * still holds (a request can wait 30 days; a question told while no tab was
 * open never reached the stream). Events change the rows at once (a request
 * made of the person is added, a settled one or a cleared pause leaves) and
 * then refetch both, debounced. A list that was asked for before such a
 * change keeps it: `seq` counts the changes, and `added` / `settled` say at
 * which one each row came or went.
 */
export type WaitingState = {
  items: WaitingItem[];
  /** The list has answered at least once. */
  loaded: boolean;
  counts: NeedsYouCounts | null;
  seq: number;
  /** Requests an event added, by row id, with the change they came at. */
  added: Record<string, { item: WaitingRequest; at: number }>;
  /** Rows an event settled, by row id, with the change they left at. */
  settled: Record<string, number>;
  /** The list fetch started last, and the change it started after. */
  listRequest: { id: string; seq: number } | null;
  countsRequestId: string | null;
  /** Rows closed on the toast, by {@link dismissKey}. */
  dismissed: DismissedEntry[];
};

const initialState = (): WaitingState => ({
  items: [],
  loaded: false,
  counts: null,
  seq: 0,
  added: {},
  settled: {},
  listRequest: null,
  countsRequestId: null,
  dismissed: loadDismissed(DISMISSED_STORAGE_KEY, DISMISSED_TTL_MS),
});

/**
 * What a close on the toast hides: this row, as it is now. A new pause of
 * the same chat (another `created_at`) shows again.
 *
 * Args:
 *   item: The row.
 */
export const dismissKey = (item: WaitingItem): string =>
  `${item.id}@${item.created_at ?? ''}`;

type TokenState = { preference: { token: string | null } };

export const loadWaiting = createAsyncThunk<
  WaitingList,
  void,
  { state: TokenState }
>('waiting/load', (_arg, { getState }) =>
  activityService.waitingForYou(getState().preference.token),
);

export const loadNeedsYouCounts = createAsyncThunk<
  NeedsYouCounts,
  void,
  { state: TokenState }
>('waiting/loadCounts', (_arg, { getState }) =>
  activityService.needsYouCounts(getState().preference.token),
);

const waitingSlice = createSlice({
  name: 'waiting',
  initialState,
  reducers: {
    /** A request made of the person (`request.created`), before the refetch. */
    waitingRequestAdded: (state, action: PayloadAction<WaitingRequest>) => {
      const item = action.payload;
      state.seq += 1;
      delete state.settled[item.id];
      state.added[item.id] = { item, at: state.seq };
      if (!state.items.some((row) => row.id === item.id))
        state.items.unshift(item);
    },
    /** Rows that no longer wait: answered, expired, cancelled, cleared. */
    waitingSettled: (state, action: PayloadAction<string[]>) => {
      const ids = new Set(action.payload);
      if (ids.size === 0) return;
      state.seq += 1;
      for (const id of ids) {
        state.settled[id] = state.seq;
        delete state.added[id];
      }
      state.items = state.items.filter((row) => !ids.has(row.id));
    },
    /** Closed on the toast (or opened), by {@link dismissKey}. */
    dismissWaiting: (state, action: PayloadAction<string[]>) => {
      const keys = new Set(action.payload);
      if (keys.size === 0) return;
      const now = Date.now();
      const cutoff = now - DISMISSED_TTL_MS;
      state.dismissed = state.dismissed.filter(
        (entry) => entry.at >= cutoff && !keys.has(entry.id),
      );
      for (const id of keys) state.dismissed.push({ id, at: now });
      if (state.dismissed.length > DISMISSED_CAP)
        state.dismissed = state.dismissed.slice(-DISMISSED_CAP);
      saveDismissed(DISMISSED_STORAGE_KEY, state.dismissed);
    },
    /** Another account: its rows and counts load next. */
    resetWaiting: (state) => ({
      ...initialState(),
      dismissed: state.dismissed,
    }),
  },
  extraReducers: (builder) => {
    builder
      .addCase(loadWaiting.pending, (state, action) => {
        state.listRequest = { id: action.meta.requestId, seq: state.seq };
      })
      .addCase(loadWaiting.fulfilled, (state, action) => {
        const request = state.listRequest;
        if (!request || request.id !== action.meta.requestId) return;
        const since = request.seq;
        const items = (action.payload.items ?? []).filter(
          (row) => !((state.settled[row.id] ?? 0) > since),
        );
        const listed = new Set(items.map((row) => row.id));
        for (const [id, { item, at }] of Object.entries(state.added)) {
          if (at > since && !listed.has(id)) items.unshift(item);
        }
        state.items = items;
        state.loaded = true;
        state.listRequest = null;
        // What the list already reflects needs no remembering.
        for (const [id, { at }] of Object.entries(state.added))
          if (at <= since) delete state.added[id];
        for (const [id, at] of Object.entries(state.settled))
          if (at <= since) delete state.settled[id];
      })
      .addCase(loadWaiting.rejected, (state, action) => {
        if (state.listRequest?.id === action.meta.requestId)
          state.listRequest = null;
      })
      .addCase(loadNeedsYouCounts.pending, (state, action) => {
        state.countsRequestId = action.meta.requestId;
      })
      .addCase(loadNeedsYouCounts.fulfilled, (state, action) => {
        if (state.countsRequestId !== action.meta.requestId) return;
        state.counts = action.payload;
        state.countsRequestId = null;
      })
      .addCase(loadNeedsYouCounts.rejected, (state, action) => {
        if (state.countsRequestId === action.meta.requestId)
          state.countsRequestId = null;
      });
  },
});

export const {
  waitingRequestAdded,
  waitingSettled,
  dismissWaiting,
  resetWaiting,
} = waitingSlice.actions;
export default waitingSlice.reducer;

const SETTLE_EVENTS: ReadonlySet<string> = new Set(
  REQUEST_EVENTS.filter((type) => type !== 'request.created'),
);

/** A `request.created` the person is asked as a row. */
function requestRow(payload: RequestEventPayload): WaitingRequest {
  return {
    kind: 'request',
    id: `request:${payload.request_id}`,
    request_id: payload.request_id,
    request_kind: payload.kind,
    title: payload.title ?? null,
    trigger: payload.trigger ?? null,
    workspace: payload.workspace ?? { id: null, name: '' },
    source: payload.source ?? null,
    conversation_id: payload.conversation_id ?? null,
    created_at: payload.created_at ?? null,
    deadline: payload.deadline ?? null,
  };
}

/** The chat a `tool.approval.*` event is about. */
const chatOf = (event: SSEEvent): string | null => {
  const id =
    (event.payload as { conversation_id?: unknown } | undefined)
      ?.conversation_id ?? event.scope?.id;
  return typeof id === 'string' && id ? id : null;
};

/**
 * Whether an event changes what waits for the person: a request they are
 * asked (made or settled), a chat pause (made or cleared), the notice of an
 * approval, a question or a request, or a backlog that skipped events.
 */
export function changesWaiting(event: SSEEvent): boolean {
  if ((REQUEST_EVENTS as readonly string[]).includes(event.type)) {
    // The starter's copy of a request they are not asked changes nothing here.
    return (
      (event.payload as { you_are_asked?: boolean } | undefined)
        ?.you_are_asked !== false
    );
  }
  return (
    event.type === 'tool.approval.required' ||
    event.type === 'tool.approval.cleared' ||
    event.type === 'backlog.truncated' ||
    isWaitingNotice(event)
  );
}

/**
 * Applies what an event says at once, then refetches the rows and the
 * counts once the burst is over.
 */
export const waitingListenerMiddleware = createListenerMiddleware();

waitingListenerMiddleware.startListening({
  predicate: (action) =>
    sseEventReceived.match(action) && changesWaiting(action.payload),
  effect: async (action, api) => {
    const event = (action as PayloadAction<SSEEvent>).payload;
    if (event.type === 'request.created') {
      const payload = event.payload as RequestEventPayload | undefined;
      // A replayed one is old news: the list loaded at start says what is open.
      if (
        payload?.request_id &&
        payload.you_are_asked &&
        payload.status === 'open' &&
        isFreshEvent(event)
      )
        api.dispatch(waitingRequestAdded(requestRow(payload)));
    } else if (SETTLE_EVENTS.has(event.type)) {
      const id = (event.payload as RequestEventPayload | undefined)?.request_id;
      if (id) api.dispatch(waitingSettled([`request:${id}`]));
    } else if (event.type === 'tool.approval.cleared') {
      const chat = chatOf(event);
      if (chat)
        api.dispatch(waitingSettled([`approval:${chat}`, `question:${chat}`]));
    }
    api.cancelActiveListeners();
    await api.delay(WAITING_REFRESH_MS);
    await Promise.all([
      api.dispatch(loadWaiting() as never),
      api.dispatch(loadNeedsYouCounts() as never),
    ]);
  },
});

type WithWorkspace = { workspace?: WorkspaceState };

/** The caller's teams and their role in each, to tell a membership change. */
const memberships = (rows: WorkspaceRow[]): string =>
  rows
    .filter((row) => row.kind === 'team')
    .map((row) => `${row.id}:${row.role ?? ''}`)
    .sort()
    .join(',');

/**
 * A team left or a changed role shows in the workspace list (reloaded on
 * `team.membership_changed` when someone else made the change): when it
 * says so, the rows of a team the person left go at once, and the rows and
 * the counts refetch (a role asked may no longer be theirs).
 */
waitingListenerMiddleware.startListening({
  actionCreator: loadWorkspaces.fulfilled,
  effect: async (_action, api) => {
    const before = (api.getOriginalState() as WithWorkspace).workspace;
    const after = (api.getState() as WithWorkspace).workspace;
    if (!before?.loaded || !after) return;
    if (memberships(before.workspaces) === memberships(after.workspaces))
      return;
    const teams = new Set(after.workspaces.map((row) => row.id));
    const gone = ((api.getState() as WithWaiting).waiting?.items ?? [])
      .filter((item) => item.workspace?.id && !teams.has(item.workspace.id))
      .map((item) => item.id);
    if (gone.length) api.dispatch(waitingSettled(gone));
    await Promise.all([
      api.dispatch(loadWaiting() as never),
      api.dispatch(loadNeedsYouCounts() as never),
    ]);
  },
});

type WithWaiting = { waiting?: WaitingState };

const NO_ITEMS: WaitingItem[] = [];

export const selectWaitingItems = (state: WithWaiting): WaitingItem[] =>
  state.waiting?.items ?? NO_ITEMS;

export const selectNeedsYouCounts = (
  state: WithWaiting,
): NeedsYouCounts | null => state.waiting?.counts ?? null;

const NO_DISMISSED: DismissedEntry[] = [];

/** The {@link dismissKey}s closed on the toast. */
export const selectDismissedWaiting = createSelector(
  (state: WithWaiting) => state.waiting?.dismissed ?? NO_DISMISSED,
  (entries): ReadonlySet<string> => new Set(entries.map((entry) => entry.id)),
);
